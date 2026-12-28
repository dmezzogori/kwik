"""
Query helpers of the CRUD classes: filter coercion, ranges of integers, secret-column detection and sorting.

``kwik.crud.autocrud`` re-exports them.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import BigInteger, Integer, SmallInteger, String, TypeDecorator, inspect
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects import postgresql
from sqlalchemy.types import NullType

from kwik.exceptions import BadRequestError

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.types import TypeEngine

    from kwik.dependencies.sorting_query import ParsedSortingQuery
    from kwik.models import Base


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

# The parameters of `AutoCRUD.get_multi` and `AutoCRUD.paginate`, which the name of a filter must not shadow.
LIST_PARAMETERS: Final[frozenset[str]] = frozenset({"skip", "limit", "sort", "search", "context", "self"})

_POSTGRESQL: Final = postgresql.dialect()
_LARGEST_BIGINT: Final[int] = 2**63 - 1
# The integer types with the largest number that each can hold. `Integer` is a base class of the other two.
_LARGEST_INTEGERS: Final[tuple[tuple[type[Integer], int], ...]] = (
    (SmallInteger, 2**15 - 1),
    (BigInteger, _LARGEST_BIGINT),
    (Integer, 2**31 - 1),
)


def _is_sensitive_column(name: str) -> bool:
    """Return whether a column name suggests the column holds a secret."""
    lowered = name.lower()
    return any(part in lowered for part in _SENSITIVE_COLUMN_NAME_PARTS)


def is_out_of_range(value: object, column_type: TypeEngine) -> bool:
    """
    Return whether `value` is an integer that a column of `column_type` cannot hold, and that no row can have.

    PostgreSQL has an error for a statement that compares the column with it, where any other value finds no rows. The
    type that the column has on PostgreSQL counts, if it has variants. One that converts its values itself, a
    `TypeDecorator`, has no known range.
    """
    if not isinstance(value, int):
        return False
    on_postgresql = column_type.dialect_impl(_POSTGRESQL)
    for integer_type, largest in _LARGEST_INTEGERS:
        if isinstance(on_postgresql, integer_type):
            return not -largest - 1 <= value <= largest
    return False


def is_no_text(column_type: TypeEngine) -> bool:
    """
    Return whether the values of `column_type` are known to be no text, in which PostgreSQL can search.

    An `Enum` is none. What has no known type may be one, and so may a `TypeDecorator`. The type that the column has
    on PostgreSQL counts, if it has variants.
    """
    on_postgresql = column_type.dialect_impl(_POSTGRESQL)
    if isinstance(on_postgresql, (NullType, TypeDecorator)):
        return False
    return isinstance(on_postgresql, SqlEnum) or not isinstance(on_postgresql, String)


def cap_rows(count: int | None) -> int | None:
    """Return a ``skip`` or a ``limit``, but at most the largest that PostgreSQL takes: no table has more rows."""
    return min(count, _LARGEST_BIGINT) if isinstance(count, int) else count


def _coerce_filter_value(attribute: object, value: object) -> object:
    """
    Read a string filter value as the Python type of the column it is compared with.

    Query-string filters arrive as text. psycopg 3 binds parameters server-side with their
    declared type, so comparing a boolean or integer column with a string fails in PostgreSQL;
    the value is therefore converted first. Values that are not strings, and attributes whose
    type has no known Python type, are returned unchanged.

    Raises:
        BadRequestError: If the string cannot be read as the column's type, or if the value is an
            integer that the column cannot hold, or a text with a NUL, which PostgreSQL has none of.

    """
    column_type = getattr(attribute, "type", None)
    if column_type is None:
        return value
    read = _read_as(column_type, value) if isinstance(value, str) else value
    if is_out_of_range(read, column_type):
        msg = f"Invalid filter value {value!r}: out of range"
        raise BadRequestError(msg)
    if isinstance(read, str) and "\0" in read:
        msg = f"Invalid filter value {value!r}"
        raise BadRequestError(msg)
    return read


def _read_as(column_type: TypeEngine, value: str) -> object:
    """Read `value` as the Python type of `column_type`, if that is known."""
    try:
        python_type = column_type.python_type
    except (AttributeError, NotImplementedError):
        return value
    if python_type is str:
        return value
    try:
        return TypeAdapter(python_type).validate_python(value)
    except ValidationError:
        msg = f"Invalid filter value {value!r}: expected {python_type.__name__}"
        raise BadRequestError(msg) from None


def sort_query[*Selected](*, model: type[Base], stmt: Select[*Selected], sort: ParsedSortingQuery) -> Select[*Selected]:
    """
    Apply sorting parameters to a SQLAlchemy select statement.

    This is the ordering step of `AutoCRUD.get_multi`, for CRUD classes that build their own
    select statement. Each field must be a mapped column of `model`; `list_allowed_fields`
    is not consulted, so callers that restrict sortable fields check them first.

    Args:
        model: The mapped class whose columns the sort fields name.
        stmt: The select statement to order, of whatever it selects.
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
            msg = f"Invalid sort field '{attr}'"
            raise BadRequestError(msg)
        model_attr = getattr(model, attr)
        if order == "asc":
            order_by.append(model_attr.asc())
        else:
            order_by.append(model_attr.desc())
    return stmt.order_by(*order_by)


class NoDatabaseConnectionError(Exception):
    """Raised when no database connection is available."""
