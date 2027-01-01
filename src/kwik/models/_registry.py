"""
Which class has each of kwik's tables: `users`, `roles`, `permissions` and `api_keys`.

The application declares these classes, or imports kwik's plain ones from `kwik.models.plain`. kwik notes a class when
Python reads it, and looks it up with `declared` when its own code runs, never while a module is imported. What is
noted belongs to the process, as the classes and their mappers do.
"""

from annotationlib import Format, get_annotations
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Column, event
from sqlalchemy.orm import ColumnProperty, Mapper, RelationshipProperty, SynonymProperty, declared_attr

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import MetaData

    from .api_key import ApiKeyColumns
    from .user import PermissionColumns, RoleColumns, UserColumns

__all__ = ["ModelNotDeclaredError", "check_models", "declared", "noted"]

_NAMES: Final = {"users": "User", "roles": "Role", "permissions": "Permission", "api_keys": "ApiKey"}
_TABLES: Final = {name: table for table, name in _NAMES.items()}
# Their relationships and the two associations lead from one to the next, so none of them works without the others.
_TOGETHER: Final = ("users", "roles", "permissions")
# What kwik sets on the class for `roles`, when it can count.
_USER_COUNT: Final = "user_count"


class ModelNotDeclaredError(RuntimeError):
    """kwik needs a class for one of its tables, and the application has neither declared nor imported one."""


class _Noted:
    """What is noted in this process."""

    def __init__(self) -> None:
        """Begin with nothing."""
        self.classes: dict[str, type] = {}
        # What maps the associations between users, roles and permissions, once these three are there.
        self.when_complete: Callable[[], None] | None = None
        # Set when an application has started: it has decided what it needs by what was there.
        self.has_started = False


_noted = _Noted()


def _path_of(cls: type) -> str:
    """Return the module and the name of a class, for an error."""
    return f"{cls.__module__}.{cls.__qualname__}"


def what_to_write(*tables: str) -> str:
    """Return the lines that declare a class for each of the tables, and the one that imports kwik's own."""
    names = [_NAMES[table] for table in tables]
    own = ", ".join(
        f'class {name}({name}Columns, Base) with __tablename__ = "{table}"'
        for name, table in zip(names, tables, strict=True)
    )
    return (
        f"Declare your own beside your models, {own}, or take kwik's: from kwik.models.plain import "
        f"{', '.join(names)}. The module that does so has to be imported before kwik uses the class"
    )


def _has_a_user_count(cls: type) -> bool:
    """Return whether a class has an attribute, an annotation or a column of the name that kwik sets on a role."""
    table = getattr(cls, "__table__", None)
    return (table is not None and _USER_COUNT in table.c) or any(
        _USER_COUNT in vars(each) or _USER_COUNT in get_annotations(each, format=Format.FORWARDREF)
        for each in cls.__mro__
    )


def table_to_note(cls: type) -> str | None:
    """
    Return the name of kwik's table that `cls` is about to declare, or None.

    An abstract class declares none, and neither does one that is derived from the noted class, with or without a table
    of its own.
    """
    table = getattr(cls, "__kwik_table__", None)
    if table is None or vars(cls).get("__abstract__", False) or _noted.classes.get(table) in cls.__mro__:
        return None
    return table


def refuse_other_base(cls: type) -> None:
    """Raise the error for a class with the columns of one of kwik's tables that is not on kwik's own base."""
    msg = (
        f"{_path_of(cls)} needs kwik.models.Base as its declarative base, with the metadata of that: the other tables "
        "of kwik refer to its own"
    )
    raise TypeError(msg)


def refuse_unfit(cls: type, table: str, metadata: MetaData) -> None:
    """
    Raise if `cls` cannot be the class for kwik's `table`, before SQLAlchemy maps it.

    Afterwards its table would be in the metadata, and the right class could not come any more.

    Raises:
        TypeError: If it has another metadata, name or schema, if it is a role with a `user_count` of its own, or if
            the table has a class already
        RuntimeError: If an application has started without a class for the table

    """
    path = _path_of(cls)
    if getattr(cls, "metadata", None) is not metadata:
        refuse_other_base(cls)
    own_table = getattr(cls, "__table__", None)
    if own_table is None:
        name = getattr(cls, "__tablename__", None)
        arguments = getattr(cls, "__table_args__", None) or ()
        options = arguments if isinstance(arguments, dict) else arguments[-1] if arguments else None
        schema = options.get("schema") if isinstance(options, dict) else None
        has_other_schema = schema is not None and schema != metadata.schema
    else:
        name, schema = own_table.name, own_table.schema
        has_other_schema = schema != metadata.schema
    if name != table:
        has = "has none" if name is None else f"has {name!r}"
        needs = f'__tablename__ = "{table}"' if own_table is None else f'a __table__ with the name "{table}"'
        msg = f"{path} needs {needs}, by which the foreign keys of kwik go, and {has}"
        raise TypeError(msg)
    if has_other_schema:
        msg = (
            f"{path} has the schema {schema!r}, and the other tables of kwik have {metadata.schema!r}: set "
            "Base.metadata.schema for all of them, before the first class"
        )
        raise TypeError(msg)
    if table == "roles" and _has_a_user_count(cls):
        msg = (
            f"{path} has a {_USER_COUNT} of its own, and kwik sets one on this class, the number of users who have the "
            "role: give yours another name"
        )
        raise TypeError(msg)
    if table in _noted.classes:
        msg = (
            f"{path} is a second class for the table {table}, which {_path_of(_noted.classes[table])} has already: "
            "keep one of the two, and import it wherever you need it"
        )
        raise TypeError(msg)
    if _noted.has_started:
        msg = (
            f"{path} comes too late: an application has started without a class for the table {table}. Import the "
            "module that declares it before that"
        )
        raise RuntimeError(msg)


def note(cls: type, table: str) -> None:
    """Note `cls`, which SQLAlchemy has mapped, as the class for kwik's `table`."""
    _noted.classes[table] = cls
    if table in _TOGETHER and _noted.when_complete is not None and not _missing():
        _noted.when_complete()


def on_complete(call: Callable[[], None]) -> None:
    """Call a function when `User`, `Role` and `Permission` are noted, which is once in a process."""
    _noted.when_complete = call


def noted(table: str) -> type[Any]:
    """
    Return the class for one of kwik's tables, whether or not the others have theirs.

    Raises:
        ModelNotDeclaredError: If there is none

    """
    try:
        return _noted.classes[table]
    except KeyError:
        msg = f"kwik has no class for the table {table}. {what_to_write(table)}"
        raise ModelNotDeclaredError(msg) from None


def _missing() -> list[str]:
    """Return which of the tables that belong together have no class."""
    return [table for table in _TOGETHER if table not in _noted.classes]


def has_models() -> bool:
    """Return whether the application has a class for one of kwik's tables at least."""
    return bool(_noted.classes)


def check_models() -> None:
    """
    Raise if the application has declared some of the classes that belong together, and not all of them.

    `User`, `Role` and `Permission` do, and `ApiKey` needs the three. With none of the four an application does without
    kwik's tables, which is no mistake. kwik calls this at the start of a `Kwik`, at the first `AsyncRunner.run`, at
    each lookup, and before SQLAlchemy sets up its mappers. Call it in the `env.py` of Alembic, where nothing of these
    runs and a missing class would be a dropped table. It cannot tell that there is no `ApiKey`, or none of the four,
    by mistake.

    Raises:
        ModelNotDeclaredError: If one is missing. The text has the lines to write.

    """
    if _noted.classes and (missing := _missing()):
        there = ", ".join(_path_of(cls) for cls in _noted.classes.values())
        names = ", ".join(_NAMES[table] for table in missing)
        if any(table in _noted.classes for table in _TOGETHER):
            why = f"User, Role and Permission belong together: there is {there}, and no {names}"
        else:
            why = f"{there} needs User, Role and Permission, and there is none of them"
        msg = f"{why}. {what_to_write(*missing)}"
        raise ModelNotDeclaredError(msg)


def refuse_other_model(table: str, own: Any) -> None:  # noqa: ANN401 - an object of one of four classes
    """
    Raise unless `own`, a CRUD object of the application, works with the class that is noted for kwik's `table`.

    kwik would write rows of the one class, and read those of the other.

    Raises:
        TypeError: If it has another class, or none
        ModelNotDeclaredError: If there is none for the table

    """
    model = noted(table)
    crud = f"CRUD{_NAMES[table]}s"
    try:
        other = getattr(own, "model", None)
    except TypeError as error:
        problem = f"got one that has missed its class: {error}"
        raise TypeError(_wrong_object(table, model, problem)) from error
    if other is model:
        return
    if isinstance(other, type):
        problem = f"{_path_of(type(own))} is for {_path_of(other)}: derive it from {crud}[{model.__name__}]"
    else:
        problem = (
            f"this {_path_of(type(own))} has no model: an __init__ of a class derived from {crud} calls "
            f"super().__init__(), and a mock is given model={model.__name__}"
        )
    raise TypeError(_wrong_object(table, model, problem))


def _wrong_object(table: str, model: type, problem: str) -> str:
    """Return the text for an object that `use_crud_users`, or the one for another `table`, does not take."""
    return (
        f"use_crud_{table} takes an object for {_path_of(model)}, the class of the application for the table {table}, "
        f"and {problem}"
    )


def require(table: str, why: str) -> None:
    """
    Raise unless kwik's `table` has a class, and `User`, `Role` and `Permission` are there, which every table needs.

    Raises:
        ModelNotDeclaredError: With `why` before the lines to write

    """
    missing = [each for each in dict.fromkeys((*_TOGETHER, table)) if each not in _noted.classes]
    if missing:
        names = ", ".join(_NAMES[each] for each in missing)
        msg = f"{why}, and there is no {names}. {what_to_write(*missing)}"
        raise ModelNotDeclaredError(msg)


def close() -> None:
    """Refuse from now on a class for a table that has none: an application has started without it."""
    _noted.has_started = True


@event.listens_for(Mapper, "after_mapper_constructed")
def _refuse_other_attributes(mapper: Mapper[Any], cls: type) -> None:
    """
    Raise for a column, an expression or a synonym in the place of a relationship of kwik, or of the rights of a user.

    kwik would read who may do what from it. SQLAlchemy calls this when it has mapped a class, and only then it is known
    what it has made of it. So the class that is refused is not noted, but its table stays in the metadata, and the
    right class cannot come any more in this process. An application ends at this error.

    Raises:
        TypeError: If the class for one of kwik's tables has something else than a relationship with such a name

    """
    table = getattr(cls, "__kwik_table__", None)
    # One that is derived from the noted class may have what it likes.
    if table is None or _noted.classes.get(table, cls) is not cls:
        return
    kwiks = next(each for each in cls.__mro__ if "__kwik_table__" in vars(each))
    for name, own in vars(kwiks).items():
        # A property or another descriptor is not mapped. Neither of these two methods sets up the mappers, for which
        # the other classes would have to be there.
        if not isinstance(own, declared_attr | property) or not mapper.has_property(name):
            continue
        mapped = mapper.get_property(name)
        if isinstance(mapped, RelationshipProperty):
            continue
        msg = (
            f"{_path_of(cls)} maps {name!r} itself, which would take the place of {kwiks.__name__}.{name}, and kwik "
            "needs that: give the attribute another name"
        )
        column = mapped.columns[0] if isinstance(mapped, ColumnProperty) else None
        if isinstance(column, Column):
            is_declared = getattr(cls, "__tablename__", None) is not None
            other = f'mapped_column("{column.name}")' if is_declared else f"__table__.c.{column.key}"
            msg = f"{msg}. The column in the database can keep its name, as with other_name = {other}"
        elif isinstance(mapped, SynonymProperty) and isinstance(own, declared_attr):
            msg = f'{msg}. Declare {name!r} as a relationship again, and make the other one its synonym("{name}")'
        # With `DeferredReflection` the class is noted before it is mapped.
        _noted.classes.pop(table, None)
        raise TypeError(msg)


@event.listens_for(Mapper, "before_configured")
def _check_before_the_mappers() -> None:
    """
    Raise for a missing class before SQLAlchemy sets up the mappers.

    It would find that out in a relationship, half-way. Then it keeps the error, and every model of the process stays
    unusable, also when the class comes later.
    """
    check_models()


def declared_model[M](model: type[M]) -> type[M]:
    """
    Return `model`, or for the columns of one of kwik's tables, as `UserColumns`, the class that is noted for it.

    Raises:
        ModelNotDeclaredError: If there is none, or if another one is missing that it needs

    """
    table = getattr(model, "__kwik_table__", None)
    if table is None or hasattr(model, "__table__"):
        return model
    return getattr(declared, _NAMES[table])


class _Declared:
    """
    kwik's own way to the classes: `declared.User` is the one for the table `users`.

    Each reading is a lookup, so what kwik keeps longer than a call has to be made at the first use.
    """

    if TYPE_CHECKING:
        User: type[UserColumns]
        Role: type[RoleColumns]
        Permission: type[PermissionColumns]
        ApiKey: type[ApiKeyColumns]
    else:

        def __getattr__(self, name: str) -> type:
            """Return the class of that name, and raise `ModelNotDeclaredError` without it, or without one it needs."""
            if name not in _TABLES:
                msg = f"{type(self).__name__!r} object has no attribute {name!r}"
                raise AttributeError(msg)
            check_models()
            return noted(_TABLES[name])


declared = _Declared()
