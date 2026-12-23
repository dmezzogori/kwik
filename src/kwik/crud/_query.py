"""
Query helpers of the CRUD classes: filter coercion, secret-column detection and sorting.

``kwik.crud.autocrud`` re-exports them.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import inspect

from kwik.exceptions import BadRequestError
from kwik.models import Base

if TYPE_CHECKING:
    from sqlalchemy import Select

    from kwik.dependencies.sorting_query import ParsedSortingQuery


class AllFields(Enum):
    """
    The type of `ALL_FIELDS`.

    A type checker needs it where a base class allows all fields and its subclasses may name some instead::

        list_allowed_fields: ClassVar[set[str] | AllFields | None] = ALL_FIELDS
    """

    ALL_FIELDS = "all fields"


# The value of ``list_allowed_fields`` that lets clients filter and sort by every column whose name does not suggest a
# secret. The names are a second guard and no guarantee: ``iban`` or ``pin`` passes it.
ALL_FIELDS: Final = AllFields.ALL_FIELDS

# Parts of a column name that mark it as holding a secret. With ``ALL_FIELDS`` such columns cannot be filtered or
# sorted on: an equality filter or an ordering on a secret lets a client that can list the model work its value out.
_SENSITIVE_COLUMN_NAME_PARTS: tuple[str, ...] = ("password", "secret", "token", "hash")


def _is_sensitive_column(name: str) -> bool:
    """Return whether a column name suggests the column holds a secret."""
    lowered = name.lower()
    return any(part in lowered for part in _SENSITIVE_COLUMN_NAME_PARTS)


def _coerce_filter_value(attribute: object, value: object) -> object:
    """
    Read a string filter value as the Python type of the column it is compared with.

    Query-string filters arrive as text. psycopg 3 binds parameters server-side with their
    declared type, so comparing a boolean or integer column with a string fails in PostgreSQL;
    the value is therefore converted first. Values that are not strings, and attributes whose
    type has no known Python type, are returned unchanged.

    Raises:
        BadRequestError: If the string cannot be read as the column's type.

    """
    if not isinstance(value, str):
        return value
    try:
        python_type = attribute.type.python_type  # type: ignore[attr-defined]
    except (AttributeError, NotImplementedError):
        return value
    if python_type is str:
        return value
    try:
        return TypeAdapter(python_type).validate_python(value)
    except ValidationError:
        msg = f"Invalid filter value {value!r}: expected {python_type.__name__}"
        raise BadRequestError(msg) from None


def sort_query[ModelType: Base](
    *, model: type[ModelType], stmt: Select[ModelType], sort: ParsedSortingQuery
) -> Select[ModelType]:
    """
    Apply sorting parameters to a SQLAlchemy select statement.

    This is the ordering step of `AutoCRUD.get_multi`, for CRUD classes that build their own
    select statement. Each field must be a mapped column of `model`; `list_allowed_fields`
    is not consulted, so callers that restrict sortable fields check them first.

    Args:
        model: The mapped class whose columns the sort fields name.
        stmt: The select statement to order.
        sort: `(field, direction)` pairs, as produced by the sorting query dependency.

    Returns:
        The statement with an `ORDER BY` clause per pair, in the given order.

    Raises:
        BadRequestError: If a field is not a mapped column of `model`.

    """
    mapper_columns = inspect(model).columns
    order_by = []
    for attr, order in sort:
        if attr not in mapper_columns:
            msg = f"Invalid sort field '{attr}' for model {model.__name__}"
            raise BadRequestError(msg)
        model_attr = getattr(model, attr)
        if order == "asc":
            order_by.append(model_attr.asc())
        else:
            order_by.append(model_attr.desc())
    return stmt.order_by(*order_by)


class NoDatabaseConnectionError(Exception):
    """Raised when no database connection is available."""
