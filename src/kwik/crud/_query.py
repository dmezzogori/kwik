"""
Query helpers of the CRUD classes: filter coercion, ranges of integers, secret-column detection and sorting.

``kwik.crud.autocrud`` re-exports them.
"""

from __future__ import annotations

import re
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import JSON, BigInteger, Integer, Numeric, SmallInteger, String, TypeDecorator, Uuid, inspect
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.ranges import AbstractRange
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
# How many digits a number of PostgreSQL has at most before and after the point, whatever the precision of the column.
_MOST_DIGITS_BEFORE: Final[int] = 131072
_MOST_DIGITS_AFTER: Final[int] = 16383
# An UUID as PostgreSQL reads it: with a hyphen after any four digits or without, and with both braces or none.
_UUID: Final = re.compile(r"(\{)?[0-9a-fA-F]{4}(-?[0-9a-fA-F]{4}){7}(?(1)\})")
# The types whose texts PostgreSQL reads in more forms than a rule here could name.
_ADDRESSES: Final = (postgresql.INET, postgresql.CIDR, postgresql.MACADDR, postgresql.MACADDR8)
# The types that PostgreSQL does not compare with a text.
_NOT_COMPARED_WITH_TEXT: Final = (
    JSON,
    AbstractRange,
    postgresql.BIT,
    postgresql.HSTORE,
    postgresql.MONEY,
    postgresql.OID,
    postgresql.REGCLASS,
    postgresql.REGCONFIG,
    postgresql.TSQUERY,
    postgresql.TSVECTOR,
)


def _is_sensitive_column(name: str) -> bool:
    """Return whether a column name suggests the column holds a secret."""
    lowered = name.lower()
    return any(part in lowered for part in _SENSITIVE_COLUMN_NAME_PARTS)


def is_out_of_range(value: object, column_type: TypeEngine) -> bool:
    """
    Return whether `value` is a number that a column of `column_type` cannot hold, and that no row can have.

    PostgreSQL has an error for a statement that compares the column with it, where any other value finds no rows. The
    type that the column has on PostgreSQL counts, if it has variants. One that converts its values itself, a
    `TypeDecorator`, has no known range.
    """
    if not isinstance(value, (int, Decimal)):
        return False
    on_postgresql = column_type.dialect_impl(_POSTGRESQL)
    if isinstance(value, Decimal):
        return isinstance(on_postgresql, Numeric) and _has_too_many_digits(value)
    for integer_type, largest in _LARGEST_INTEGERS:
        if isinstance(on_postgresql, integer_type):
            return not -largest - 1 <= value <= largest
    return False


def _has_too_many_digits(value: Decimal) -> bool:
    """Return whether PostgreSQL has no number like this, be the column as it may."""
    exponent = value.as_tuple().exponent
    # The infinite ones and NaN have a letter there, and PostgreSQL has them.
    return isinstance(exponent, int) and (value.adjusted() >= _MOST_DIGITS_BEFORE or exponent < -_MOST_DIGITS_AFTER)


def is_compared_with_text(column_type: TypeEngine) -> bool:
    """Return whether a filter with a text can be about a column of this type: False for JSON, ranges and the like."""
    return not isinstance(column_type.dialect_impl(_POSTGRESQL), _NOT_COMPARED_WITH_TEXT)


def is_address(column_type: TypeEngine) -> bool:
    """Return whether only PostgreSQL can say which texts are a value of the type: one of a network or a device."""
    return isinstance(column_type.dialect_impl(_POSTGRESQL), _ADDRESSES)


def has_no_order(column_type: TypeEngine) -> bool:
    """Return whether PostgreSQL cannot sort by a column of the type, which is so for JSON and not for JSONB."""
    on_postgresql = column_type.dialect_impl(_POSTGRESQL)
    return isinstance(on_postgresql, JSON) and not isinstance(on_postgresql, postgresql.JSONB)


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
        BadRequestError: If the string cannot be read as the column's type, or if the value is a
            number that the column cannot hold, or a text with a NUL, which PostgreSQL has none of.

    """
    column_type = getattr(attribute, "type", None)
    if column_type is None:
        return value
    read = _read_as(column_type, value) if isinstance(value, str) else value
    if is_out_of_range(read, column_type):
        msg = f"Invalid filter value {value!r}: out of range"
        raise BadRequestError(msg)
    if isinstance(read, str) and ("\0" in read or not _can_be_a_value(read, column_type)):
        msg = f"Invalid filter value {value!r}"
        raise BadRequestError(msg)
    return read


def _can_be_a_value(value: str, column_type: TypeEngine) -> bool:
    """
    Return whether PostgreSQL reads a text as a value of a type whose values are texts here and not there.

    An `Enum` that is no type of the database, but a text with a check, takes any text and finds no row.
    """
    on_postgresql = column_type.dialect_impl(_POSTGRESQL)
    if isinstance(on_postgresql, postgresql.ENUM):
        return value in on_postgresql.enums
    return not isinstance(on_postgresql, Uuid) or _UUID.fullmatch(value) is not None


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
