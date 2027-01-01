"""
What a schema gives to write into a row of users, roles or permissions.

A dump of a schema can have more names than the schema declares: those of a client, with ``extra="allow"``, and those of
computed fields, aliases and serializers. And a class has more names than it has columns. `values_from` lets a name
through only when it is a field of the one and a column of the other.
"""

from copy import copy
from typing import TYPE_CHECKING, Final

from pydantic import RootModel
from sqlalchemy import Column, inspect

if TYPE_CHECKING:
    from pydantic import BaseModel

    from kwik.models import Base

__all__ = ["values_from"]

# What the server alone decides: the key, the password, and who has written a row and when.
_SERVER_COLUMNS: Final = frozenset(
    {
        "id",
        "hashed_password",
        "creation_time",
        "last_modification_time",
        "creator_user_id",
        "last_modifier_user_id",
    }
)


def _sorted_columns(model: type[Base]) -> tuple[set[str], set[str]]:
    """
    Return the names under which a schema may write a column of `model`, and those that it must not declare.

    A class may map a column under another name than the column has. It is the server's then under both of them.
    """
    writable, refused = set[str](), set[str]()
    for attribute in inspect(model).column_attrs:
        # An expression, as `Role.user_count`, is an attribute of this kind too.
        if all(isinstance(column, Column) for column in attribute.columns):
            names = {attribute.key, *(column.name for column in attribute.columns)}
            if names & _SERVER_COLUMNS:
                refused |= names
            else:
                writable.add(attribute.key)
    return writable, refused


def _fields_to_write(schema: type[BaseModel], model: type[Base]) -> set[str]:
    """
    Return the fields of `schema` that are columns of `model`.

    Raises:
        TypeError: If the schema declares a field for a column that the server alone writes

    """
    # The one field of a `RootModel` is no name in its dump, which has the names that a client has sent.
    declared = set() if issubclass(schema, RootModel) else set(schema.model_fields)
    writable, refused = _sorted_columns(model)
    if forged := sorted(declared & refused):
        msg = (
            f"{schema.__name__} declares {', '.join(map(repr, forged))}, which no schema writes to {model.__name__}: "
            "leave it out of the schema, and hand what the server decides to create_from_values or update_from_values"
        )
        raise TypeError(msg)
    return declared & writable


def values_from(schema: BaseModel, model: type[Base], *, exclude_unset: bool) -> dict[str, object]:
    """
    Return what `schema` gives to write into a row of `model`, by the names of the model's attributes.

    The values are those of ``model_dump``. Whatever is in the dump and is no field that the schema declares is passed
    over, also when it is a column, and so is a field that is no column: an override of `create` or `update` may read
    it. With `exclude_unset` only the fields count that somebody has set.

    Raises:
        TypeError: If the schema declares a field for the key, the password or an audit column, whether it is set or
            not, or if its dump has no fields

    """
    names = _fields_to_write(type(schema), model)
    extra = schema.model_extra
    if exclude_unset:
        # Pydantic counts the extras as set, and one can have the name of a field that reads another key.
        names &= schema.model_fields_set - set(extra or ())
    if extra:
        # In the dump such an extra would take the place of the field.
        schema = copy(schema)
        schema.model_extra.clear()  # type: ignore[union-attr]
    if not names:
        return {}
    # With `include` nothing else is serialized, as a password, which a warning of Pydantic could show.
    dump = schema.model_dump(include=names, by_alias=False, exclude_unset=exclude_unset)
    if not isinstance(dump, dict):
        msg = f"{type(schema).__name__} gives a {type(dump).__name__} and no fields: look at its serializer"
        raise TypeError(msg)
    return {name: value for name, value in dump.items() if name in names}
