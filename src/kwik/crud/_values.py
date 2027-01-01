"""
What a schema gives to write into a row of users, roles or permissions, and which columns of the application there are.

A dump of a schema can have more names than the schema declares: those of a client, with ``extra="allow"``, and those of
computed fields, aliases and serializers. And a class has more names than it has columns. `values_from` lets a name
through only when it is a field of the one and a column of the other.
"""

import warnings
from copy import copy
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from pydantic import BaseModel, Field, RootModel, create_model
from sqlalchemy import Column, inspect
from sqlalchemy.ext.hybrid import hybrid_property

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from sqlalchemy.orm import Mapper

    from kwik.models import Base

    from .context import Context

__all__ = [
    "Names",
    "names_of",
    "names_of_the_hash",
    "refuse_columns",
    "refuse_columns_for",
    "values_from",
    "who_writes",
    "with_columns",
]

# The column with the hash of a password, and the attribute that kwik has for it.
_HASH: Final = "hashed_password"
# What the server alone decides: the key, the password, and who has written a row and when.
_SERVER_COLUMNS: Final = frozenset(
    {
        "id",
        _HASH,
        "creation_time",
        "last_modification_time",
        "creator_user_id",
        "last_modifier_user_id",
    }
)


def who_writes(column: str, *, kept: bool, context: Context[Any]) -> dict[str, int]:
    """
    Return the user of the context as the value of an audit column, if the class keeps it and the context has a user.

    Without a value a row gets the user that `kwik.database.set_audit_user` has named, if it has named one.
    """
    return {column: context.user.id} if kept and context.user is not None else {}


class Names(NamedTuple):
    """The names that a class has for its columns, by what a schema may do with them."""

    writable: set[str]
    # Of the writable ones, those of the application, which kwik's class for the table does not have.
    added: set[str]
    # Of the columns that the server alone writes, each under its own name and under that of its attribute.
    refused: set[str]
    # Ways to write a column that is no attribute of its own, with what each is.
    indirect: dict[str, str]
    # Names of the columns that kwik's class has or that the server alone writes, second names for them among them.
    kwiks: set[str]


def _names_of_kwik(model: type[Base]) -> set[str]:
    """Return the names that `model` has from `UserColumns`, or from what kwik has for another of its tables."""
    of_table = (each for each in model.__mro__ if "__kwik_table__" in vars(each))
    return {name for each in of_table for base in each.__mro__ for name in vars(base)}


def _second_names(mapper: Mapper[Any], kwiks: set[str]) -> dict[str, str]:
    """
    Return what each attribute is that is for a column of kwik, where that has an attribute of kwik too.

    Kwik asks for more before it writes some of its columns, as the email, and goes by its own names then.
    """
    named = {column: each.key for each in mapper.column_attrs if each.key in kwiks for column in each.columns}
    return {
        each.key: f"a second name for the column of {named[column]!r}"
        for each in mapper.column_attrs
        for column in each.columns
        if named.get(column, each.key) != each.key
    }


def _target_of(name: str, mapper: Mapper[Any]) -> str:
    """Return the name to which a synonym leads, also through others. Any other name is its own."""
    while name in mapper.synonyms:
        name = mapper.synonyms[name].name
    return name


def names_of_the_hash(model: type[Base]) -> set[str]:
    """Return the names under which an object of `model` has the hash of a password."""
    mapper = inspect(model)
    hashes = {
        column
        for each in mapper.column_attrs
        for column in each.columns
        if isinstance(column, Column) and _HASH in {each.key, column.name}
    }
    names = {each.key for each in mapper.column_attrs if not hashes.isdisjoint(each.columns)}
    return names | {name for name in mapper.synonyms.keys() if _target_of(name, mapper) in names}  # noqa: SIM118 - as below


def names_of(model: type[Base]) -> Names:
    """Return the names for the columns of `model`. One with which nothing is written is not among them."""
    mapper = inspect(model)
    names = Names(set(), set(), set(), {}, set())
    keys = set(mapper.primary_key)
    kwiks = _names_of_kwik(model)
    for attribute in mapper.column_attrs:
        columns = attribute.columns
        # An expression, as `Role.user_count`, is an attribute of this kind too.
        if not all(isinstance(column, Column) for column in columns):
            continue
        both = {attribute.key, *(column.name for column in columns)}
        # Of a class that is joined to another one, the mapper names the key of the first table only.
        if both & _SERVER_COLUMNS or any(column.primary_key or column in keys for column in columns):
            names.refused.update(both)
        else:
            names.writable.add(attribute.key)
    second = _second_names(mapper, kwiks)
    names.indirect.update(second)
    names.writable.difference_update(names.indirect)
    names.added.update(names.writable - kwiks)
    # Before the synonyms and hybrid properties, which are no columns.
    names.kwiks.update(names.refused, second, names.writable - names.added)
    for name, descriptor in mapper.all_orm_descriptors.items():
        if isinstance(descriptor, hybrid_property) and descriptor.fset is not None:
            names.indirect[name] = "a hybrid property"
    for name in mapper.synonyms.keys():  # noqa: SIM118 - no dict: it gives the synonyms and not their names
        target = _target_of(name, mapper)
        if target in names.refused:
            names.refused.add(name)
        elif target in names.writable or target in names.indirect:
            names.indirect[name] = f"a synonym of {target!r}"
    return names


def refuse_columns(columns: Mapping[str, object], model: type[Base], said_of_kwiks: Callable[[list[str]], str]) -> None:
    """
    Raise a `TypeError` for a name that is none of the columns that the application has added to `model`.

    For values that are given by name. `said_of_kwiks` returns the text for the names of columns that kwik has or sets;
    the error for any other name says that `model` has no such column. No value is in a text.

    Raises:
        TypeError: If there is such a name

    """
    names = names_of(model)
    refused = columns.keys() - names.added
    if taken := sorted(refused & names.kwiks):
        raise TypeError(said_of_kwiks(taken))
    if refused:
        # A key can be anything that a mapping takes, also what cannot be sorted or joined.
        unknown = sorted(name if isinstance(name, str) else repr(name) for name in refused)
        msg = f"{model.__name__} has no column for: {', '.join(unknown)}"
        raise TypeError(msg)


def _is_no_field(name: str) -> bool:
    """
    Return whether no schema can carry a value under this name.

    Pydantic keeps no field that begins with an underscore, and `model_construct` has `cls` for its class. Of the names
    that begin with ``model_`` and that `BaseModel` has, Pydantic refuses some as fields and reads others as its own,
    and the rest, as ``model_copy``, would hide a member of the schema.
    """
    return name.startswith("_") or name == "cls" or (name.startswith("model_") and hasattr(BaseModel, name))


def refuse_columns_for(columns: Mapping[str, object], model: type[Base], schema: type[BaseModel]) -> None:
    """
    Raise a `TypeError` for a name that `with_columns` cannot put onto a `schema` for a row of `model`.

    That is a name that `refuse_columns` refuses, one that no schema can declare, and one of a field that `schema` has,
    whose value it would replace, as that of the password.

    Raises:
        TypeError: If there is such a name

    """
    refuse_columns(
        columns, model, lambda taken: f"kwik sets these columns of {model.__name__} itself: {', '.join(taken)}"
    )
    if lost := sorted(name for name in columns if _is_no_field(name) or name in schema.model_fields):
        msg = f"a schema cannot carry a value for these columns of {model.__name__}: {', '.join(lost)}"
        raise TypeError(msg)


def _with_fields(schema: type[BaseModel], names: tuple[str, ...]) -> type[BaseModel]:
    """
    Return a class derived from `schema` with a field of any type for each name.

    Its dump keeps the value of such a field as it is, and its ``repr`` leaves it out, since it may be a secret.
    """
    fields: dict[str, Any] = {name: (Any, Field(repr=False)) for name in names}
    with warnings.catch_warnings():
        # Pydantic warns of a field that is called as a method of a schema, as `copy`.
        warnings.simplefilter("ignore", UserWarning)
        derived = create_model(schema.__name__, __base__=schema, **fields)

    def model_dump(self: BaseModel, *, mode: str = "python", **arguments: Any) -> dict[str, Any]:  # noqa: ANN401 - as Pydantic
        dump = schema.model_dump(self, mode=mode, **arguments)
        # A field of any type is dumped by what its value is: a dataclass or a model would arrive as a dict.
        if mode == "python":
            dump.update({name: self.__dict__[name] for name in names if name in dump})
        return dump

    derived.model_dump = model_dump  # type: ignore[method-assign]
    return derived


def with_columns[S: BaseModel](schema: S, model: type[Base], columns: Mapping[str, object] | None) -> S:
    """
    Return `schema` with the values of `columns` for columns that the application has added to `model`.

    For kwik's seeds and test data, whose schemas are kwik's own. Without columns it is `schema` itself. With them it is
    an object of a class derived from that of `schema`, which declares a field for each, so that `values_from` lets them
    through. Nothing is validated again, and the values are the objects that were given.

    Raises:
        TypeError: As `refuse_columns_for`

    """
    if not columns:
        return schema
    refuse_columns_for(columns, model, type(schema))
    derived = _with_fields(type(schema), tuple(columns))
    values: dict[str, Any] = {**schema.__dict__, **columns}
    return cast("S", derived.model_construct(_fields_set=schema.model_fields_set | columns.keys(), **values))


def _fields_to_write(schema: type[BaseModel], model: type[Base], apart_from: Collection[str]) -> set[str]:
    """
    Return the fields of `schema` that are columns of `model`.

    Raises:
        TypeError: As `values_from`

    """
    # The one field of a `RootModel` is no name in its dump, which has the names that a client has sent.
    declared = set() if issubclass(schema, RootModel) else set(schema.model_fields) - set(apart_from)
    names = names_of(model)
    if forged := sorted(declared & names.refused):
        msg = (
            f"{schema.__name__} declares {', '.join(map(repr, forged))}, which no schema writes to {model.__name__}: "
            "leave it out of the schema, and hand what the server decides to create_from_values or update_from_values"
        )
        raise TypeError(msg)
    if indirect := sorted(declared & names.indirect.keys()):
        what = ", ".join(f"{name!r}, {names.indirect[name]} of {model.__name__}" for name in indirect)
        msg = (
            f"{schema.__name__} declares {what}, and a schema writes columns only: declare the column by the name of "
            "its attribute, or let an override hand the value to create_from_values or update_from_values"
        )
        raise TypeError(msg)
    return declared & names.writable


def values_from(
    schema: BaseModel, model: type[Base], *, exclude_unset: bool, apart_from: Collection[str] = ()
) -> dict[str, object]:
    """
    Return what `schema` gives to write into a row of `model`, by the names of the model's attributes.

    The values are those of ``model_dump``. Whatever is in the dump and is no field that the schema declares is passed
    over, also when it is a column, and so is a field with which nothing of the row is written, as a relationship: an
    override of `create` or `update` may read it. With `exclude_unset` only the fields count that somebody has set. The
    fields in `apart_from` are not looked at, for a caller that does something else with them.

    Raises:
        TypeError: If the schema declares a field for a key, the password or an audit column, or for a synonym, a
            hybrid property or a second name that would write a column, whether it is set or not. Or if its dump has no
            fields

    """
    names = _fields_to_write(type(schema), model, apart_from)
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
