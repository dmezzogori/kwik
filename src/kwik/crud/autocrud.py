"""
Complete CRUD operations class for database models.

Every operation that touches the database is a coroutine. Objects are loaded explicitly: an object a write returns is
reloaded with the class's ``select_options``, so what the options load (deferred columns they undefer, relationships
they eager-load) and the database-generated columns are readable without another query.

A list has the ``list_options`` in their place, if the class has any, and the read before an update the
``update_options``. `get`, `get_if_exist` and `delete` take ``options`` for one call. A ``with_loader_criteria`` of the
``select_options`` counts in all of them: it says which rows there are, and not what is loaded.
"""

import re
from annotationlib import Format
from collections.abc import Collection, Mapping
from contextlib import asynccontextmanager, nullcontext
from inspect import Parameter, getattr_static, signature
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn

from pydantic import BaseModel
from sqlalchemy import (
    ColumnElement,
    Select,
    SQLColumnExpression,
    String,
    cast,
    func,
    inspect,
    literal,
    null,
    or_,
    select,
    type_coerce,
)
from sqlalchemy.exc import DataError, NoResultFound
from sqlalchemy.orm import RelationshipProperty
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.types import NULLTYPE, NullType

from kwik._removed_names import removed_names
from kwik._sqlalchemy_private import (
    applies_to_select_of,
    condition_of,
    cuts_or_merges_rows,
    limited_class,
    locks_rows,
    narrowed_by,
)

# The query helpers live in a module of their own; they stay importable from here.
from kwik.crud._query import (  # noqa: F401
    _SENSITIVE_COLUMN_NAME_PARTS,
    ALL_FIELDS,
    LIST_PARAMETERS,
    AllFields,
    NoDatabaseConnectionError,
    _coerce_filter_value,
    _is_sensitive_column,
    cap_rows,
    has_no_order,
    is_address,
    is_compared_with_text,
    is_no_text,
    is_out_of_range,
    sort_query,
)
from kwik.exceptions import BadRequestError, DuplicatedEntityError, EntityNotFoundError
from kwik.logging import logger
from kwik.models import Base, UserColumns
from kwik.models._registry import declared_model

from ._duplicates import refuse_duplicate
from ._generics import ModelAttribute, resolved, types_for, types_given_to
from ._loading import (
    criteria_count_in_relationships,
    criteria_of,
    forget_collections,
    held_object,
    limits,
    one_or_none,
    read_again,
    read_whole,
    replaced_by,
    tuple_of_options,
    with_conditions,
)
from ._values import who_writes
from .context import Context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from sqlalchemy.orm import LoaderCriteriaOption
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.dependencies.sorting_query import ParsedSortingQuery
    from kwik.exceptions import KwikError

__all__ = ["ALL_FIELDS", "AllFields", "AutoCRUD", "NoDatabaseConnectionError", "sort_query"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, {"_sort_query": "kwik.crud.sort_query"})

_NO_PARAMETERS = (
    "Model type must be specified via generic type parameters: "
    "AutoCRUD[Context, Model, CreateSchema, UpdateSchema, PrimaryKeyType]"
)

# The methods to which kwik hands `options`, each with the parameters that an override of it has. `get` gives the first
# two arguments of `_get` by position.
_READS: Mapping[str, str] = MappingProxyType(
    {
        "get": "(self, *, entity_id, context, options=None)",
        "get_if_exist": "(self, *, entity_id, context, options=None)",
        "_get": "(self, entity_id, context, options=None)",
    }
)
# The same for a class whose rows a route of kwik deletes with options.
READS_AND_DELETION: Mapping[str, str] = MappingProxyType(
    {**_READS, "delete": "(self, *, entity_id, context, options=())"}
)
# The methods of each class of kwik, by their names, as `note_kwiks_own` has found them.
_KWIKS_OWN: dict[type, Mapping[str, object]] = {}


def note_kwiks_own(cls: type[AutoCRUD[Any, Any, Any, Any, Any]]) -> None:
    """
    Let `AutoCRUD._is_kwiks_own` know the methods of `cls`, a class of kwik, as they are now.

    Its module calls this once, after the class. So a function that somebody assigns to the class later is not kwik's.
    """
    _KWIKS_OWN[cls] = MappingProxyType(dict(vars(cls)))


def _first(places: Sequence[Mapping[str, object]], name: str) -> object:
    """Return what the first of `places` that has `name` has for it."""
    return next(place[name] for place in places if name in place)


def _always_has_a_user(context: object) -> bool:
    """Return whether the user of a context, given as its type, is one with the columns of kwik, and never None."""
    ways = types_given_to(Context, resolved(context))
    users = [resolved(user) for (user,) in ways]
    return bool(users) and all(isinstance(user, type) and issubclass(user, UserColumns) for user in users)


class AutoCRUD[Ctx: Context, ModelType: Base, CreateSchemaType: BaseModel, UpdateSchemaType: BaseModel, PkType]:
    """Complete CRUD implementation combining create, read, update, and delete operations."""

    # The methods that kwik gives ``options``, each with what an override of it takes.
    _takes_options: ClassVar[Mapping[str, str]] = _READS

    if TYPE_CHECKING:
        model: type[ModelType]
    else:
        model = ModelAttribute()
    # The fields that clients may filter and sort lists by. Unset, there are none: an equality filter on a column
    # reveals its value, also when the response leaves the column out. `ALL_FIELDS` allows every mapped column whose
    # name does not suggest a secret (password, secret, token, hash).
    list_allowed_fields: ClassVar[set[str] | AllFields | None] = None
    # Names for values that are no column, such as the name of a related row, each a column expression with one value
    # for each row of the model. Such a name is a field like a column then: clients can filter and sort by it if
    # `list_allowed_fields` names it, which `ALL_FIELDS` does not.
    list_expressions: ClassVar[Mapping[str, SQLColumnExpression[Any]]] = MappingProxyType({})
    # The order of a list that nobody has asked an order for, before the primary key: pairs of a field and ``asc`` or
    # ``desc``. It is not the client's, so `list_allowed_fields` does not matter.
    list_default_sort: ClassVar[Sequence[tuple[str, str]]] = ()
    # The fields in which the `search` of `paginate` and `filtered` looks, each of them a text. Without any there is no
    # search. Whoever may list the rows can read such a field letter by letter, also when `list_allowed_fields` does
    # not name it, so name only what the response shows.
    list_search_fields: ClassVar[Sequence[str]] = ()
    # Loader options for a row: for `get`, `get_if_exist` and `create_if_not_exist`, and for the reload after a create
    # or an update, e.g. undeferring column properties the read schema serializes. A `with_loader_criteria` among them
    # says which rows there are, and counts in every call, whatever the options below or those of the call are.
    select_options: ClassVar[tuple[ExecutableOption, ...]] = ()
    # Loader options for the rows of a list: for `get_multi` and `paginate`, and for the lists of users, roles and
    # permissions that kwik makes itself. None is `select_options`, and an empty tuple loads nothing.
    list_options: ClassVar[tuple[ExecutableOption, ...] | None] = None
    # Loader options for the row that an update is about to change, such as a relationship that a validator of the model
    # reads. A collection that the update replaces needs none. What `update` returns has `select_options`.
    update_options: ClassVar[tuple[ExecutableOption, ...]] = ()
    # Whether create and update, also those from values, raise `DuplicatedEntityError` where a unique constraint or
    # unique index of the model refuses the row, as `refuse_duplicate` does. Off, the `IntegrityError` of the database
    # is raised, and ends the transaction. On, each write sends a savepoint.
    refuse_duplicates: ClassVar[bool] = False

    def __init_subclass__(cls, **further: Any) -> None:  # noqa: ANN401 - what a class statement may give
        """
        Refuse an override that does not take the ``options`` that kwik gives it: here, and not at the first request.

        Raises:
            TypeError: If there is one, of the class itself or of a mixin. The text has the line to write

        """
        super().__init_subclass__(**further)
        for name, parameters in cls._takes_options.items():
            try:
                taken = signature(getattr(cls, name), annotation_format=Format.FORWARDREF).parameters
            except TypeError, ValueError:  # nothing that can be called, or nothing that says how
                continue
            by_name = {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}
            if not any(
                each.kind is Parameter.VAR_KEYWORD or (each.name == "options" and each.kind in by_name)
                for each in taken.values()
            ):
                owner = next(each for each in cls.__mro__ if name in vars(each))
                msg = (
                    f"{owner.__name__}.{name} needs the argument options, and has to hand it on: "
                    f"async def {name}{parameters}"
                )
                raise TypeError(msg)

    def __init__(self) -> None:
        """
        CRUD object with default methods to Create, Read, Update, Delete (CRUD).

        The model type is automatically extracted from the generic type parameters. Where no class names a model, it is
        the default of the parameter, or else its bound.

        Raises:
            ValueError: If neither gives a model, or if the model has audit columns and the context is none of those
                that always have a user

        """
        # Extract the types of the context and of the model from the generic parameters
        self.model = self._model_from(type(self))

        # Check for audit trail fields using SQLAlchemy introspection
        model_columns = inspect(self.model).columns
        self.record_creator_user_id = "creator_user_id" in model_columns
        self.record_modifier_user_id = "last_modifier_user_id" in model_columns

        # Determine allowed fields for list queries
        if self.list_allowed_fields is ALL_FIELDS:
            self._list_allowed_fields = {name for name in model_columns.keys() if not _is_sensitive_column(name)}  # noqa: SIM118
        else:
            self._list_allowed_fields = set(self.list_allowed_fields or ())
        self._check_lists()
        self._check_criteria()

    def _is_kwiks_own(self, *names: str) -> bool:
        """
        Return whether the object has each of the methods `names` as kwik has made it, in `AutoCRUD` or a class below.

        What an application does in a method of its own, kwik does not know. So where kwik takes a shorter way, it asks
        this first. A method is replaced by a class, a mixin, the object itself, or a class of kwik to which somebody
        has assigned another function, whether that is a plain function, a ``staticmethod`` or a ``partial``.

        Without `names` these are all methods of kwik but the special ones, as ``__init__``.
        """
        kwiks = [_KWIKS_OWN[cls] for cls in type(self).__mro__ if cls in _KWIKS_OWN]
        places = [vars(self), *(vars(cls) for cls in type(self).__mro__)]
        wanted = names or {
            name for noted in kwiks for name, each in noted.items() if callable(each) and not name.startswith("__")
        }
        return all(_first(places, name) is _first(kwiks, name) for name in wanted)

    def _model_from(self, annotation: object) -> type[ModelType]:
        """
        Return the model of a class, or of one with types in brackets, whose context has to fit it.

        Raises:
            ValueError: As `__init__`

        """
        ctx_type, named, *_ = types_for(AutoCRUD, annotation, model_at=1, example=_NO_PARAMETERS)
        # kwik's own classes name the columns of a table, and work with the class that the application has declared.
        model = declared_model(named)
        columns = inspect(model).columns
        # Validate consistency: if model has audit fields, the user of the context cannot be None
        if ("creator_user_id" in columns or "last_modifier_user_id" in columns) and not _always_has_a_user(ctx_type):
            msg = (
                f"Model {model.__name__} has audit trail fields (creator_user_id/last_modifier_user_id) "
                f"but Context parameter is {getattr(ctx_type, '__name__', ctx_type)}. "
                f"Use UserCtx as the first generic parameter: AutoCRUD[UserCtx, {model.__name__}, ...] "
                f"to ensure user information is available for audit trail functionality."
            )
            raise ValueError(msg)
        return model

    def _check_lists(self) -> None:
        """
        Check what the class says about its lists: here, and not at the first client that uses it.

        The mappers are not configured, and no hybrid property is read, since a model that a relationship names may be
        in a module that is imported later.

        Raises:
            ValueError: If one of the attributes is wrong. The text names the class, the attribute and the field.

        """
        for name, expression in self.list_expressions.items():
            self._check_expression(name, expression)
        for name in sorted(self._list_allowed_fields):
            self._refuse_unknown_field("list_allowed_fields", name)
        for entry in self.list_default_sort:
            match entry:
                case (str(name), "asc" | "desc"):
                    self._refuse_unknown_field("list_default_sort", name)
                case _:
                    self._refuse_list(
                        "list_default_sort", f"has {entry!r}, which is no pair of a field and 'asc' or 'desc'"
                    )
        if isinstance(self.list_search_fields, str):
            fields = self.list_search_fields
            self._refuse_list("list_search_fields", f"is the text {fields!r}, and has to be a tuple: ({fields!r},)")
        for name in self.list_search_fields:
            self._refuse_unknown_field("list_search_fields", name)
            field = self.list_expressions.get(name, inspect(self.model).columns.get(name))
            if field is not None and is_no_text(getattr(field, "type", NULLTYPE)):
                self._refuse_list(
                    "list_search_fields",
                    f"names '{name}', which is no text: give a cast(..., String) of it a name in list_expressions",
                )

    def _check_criteria(self) -> None:
        """
        Refuse a criteria of the class that SQLAlchemy would leave out: here, as `_check_lists` does.

        What is no collection yet is left to the calls that use it, since a property may go by what only a
        request has. `create` and `create_from_values` read back the row that they have written, and raise nothing.

        Raises:
            ValueError: As `_refuse_unapplied`

        """
        for attribute in ("select_options", "list_options", "update_options"):
            options = getattr_static(self, attribute)
            if isinstance(options, Collection):
                self._refuse_unapplied(attribute, options)

    def _refuse_unapplied(self, attribute: str, options: Collection[ExecutableOption]) -> None:
        """
        Refuse a criteria among `options` that SQLAlchemy would not apply to a select of the model, which it limits.

        Every call would show and change what it is meant to hide. One for a class that is not mapped, as a mixin, is
        refused whatever the model is: without ``include_aliases=True`` SQLAlchemy applies it to related rows that come
        by a join, as with ``joinedload``, and to nothing else. So a deletion, or the same relationship loaded in
        another way, would not go by it. One for a mapped class from which the model is not derived passes, since
        SQLAlchemy applies it to that class.

        Raises:
            ValueError: If there is one. The text names the class and the `attribute`, and has what to write

        """
        for criteria in criteria_of(tuple(options)):
            limited = limited_class(criteria)
            if limited is None or applies_to_select_of(criteria, self.model):
                continue
            is_for_the_model = limits(criteria, self.model)
            if is_for_the_model or inspect(limited, raiseerr=False) is None:
                written = f"with_loader_criteria({limited.__name__}, ..."
                applied_to = f"{self.model.__name__} only" if is_for_the_model else "related rows only in a join or"
                self._refuse_list(
                    attribute,
                    f"has a {written}), which SQLAlchemy applies to {applied_to} with include_aliases=True: write "
                    f"{written}, include_aliases=True), or, if it is for the rows of a relationship alone, "
                    f"selectinload({self.model.__name__}.<relationship>.and_(...))",
                )

    def _refuse_list(self, attribute: str, problem: str) -> NoReturn:
        """Raise the error for an `attribute` that says something wrong: about the lists, or about which rows."""
        msg = f"{type(self).__name__}.{attribute} {problem}"
        raise ValueError(msg)

    def _check_expression(self, name: str, expression: object) -> None:
        """Refuse an entry of `list_expressions` that no list could use, or that would give a name two meanings."""
        model = self.model.__name__
        if name in inspect(self.model).all_orm_descriptors or self._is_attribute(name):
            self._refuse_list("list_expressions", f"has '{name}', which is an attribute of {model}: take another name")
        if name in LIST_PARAMETERS or not re.fullmatch(r"\w+", name):
            self._refuse_list(
                "list_expressions",
                f"has '{name}', which no request can name: take letters, digits and underscores, and none of "
                f"{', '.join(sorted(LIST_PARAMETERS))}",
            )
        is_relationship = isinstance(getattr(expression, "prop", None), RelationshipProperty)
        if not isinstance(expression, SQLColumnExpression) or is_relationship:
            self._refuse_list(
                "list_expressions",
                f"has no column expression for '{name}': a select becomes one with scalar_subquery()",
            )
        # A column gets the type of the one that its foreign key names, also when that table is imported later.
        is_untyped = isinstance(getattr(expression, "type", None), NullType) and not getattr(
            expression, "foreign_keys", None
        )
        if name in self._list_allowed_fields and is_untyped:
            self._refuse_list(
                "list_expressions",
                f"has an expression without a type for '{name}', so that the value of a filter cannot be read: give "
                "it one, a function with type_=",
            )

    def _is_attribute(self, name: str) -> bool:
        """Return whether the model has a value for `name` in a statement. A relationship is not one."""
        attributes = inspect(self.model).all_orm_descriptors
        if name in attributes:
            return not isinstance(getattr(attributes[name], "prop", None), RelationshipProperty)
        return isinstance(getattr(self.model, name, None), ColumnElement)

    def _refuse_unknown_field(self, attribute: str, name: str) -> None:
        """Refuse a `name` in an `attribute` that is no field of a list."""
        if name not in self.list_expressions and not self._is_attribute(name):
            self._refuse_list(
                attribute,
                f"names '{name}', which is no column, column property, synonym or hybrid property of "
                f"{self.model.__name__}, and is not in list_expressions",
            )

    def _with_criteria(self, options: Sequence[ExecutableOption] | None) -> tuple[ExecutableOption, ...]:
        """Return `options`, or `select_options` for None, with the criteria of `select_options`, none of them twice."""
        own = tuple_of_options(self.select_options)
        # Once more, for a property and for what an `__init__` has set: the object was not looked at with these.
        self._refuse_unapplied("select_options", own)
        if options is None:
            return own
        given = tuple_of_options(options)
        return (*given, *(each for each in criteria_of(own) if each not in given))

    def _options_of_lists(self) -> tuple[ExecutableOption, ...]:
        """Return the options for a list of the rows, which `options_of` gives to the other classes of kwik too."""
        options = self.list_options
        if options is not None:
            options = tuple_of_options(options)
            self._refuse_unapplied("list_options", options)
        return self._with_criteria(options)

    def _options_before_update(self) -> tuple[ExecutableOption, ...]:
        """Return the `update_options`, which an update has to look at each time, as `_with_criteria` does."""
        options = tuple_of_options(self.update_options)
        self._refuse_unapplied("update_options", options)
        return options

    def _row_statement(self, primary_key: Sequence[object], options: Sequence[ExecutableOption]) -> Select[ModelType]:
        """
        Return a select of the row with `primary_key` that applies `options`.

        Each key value is bound with its column's type, so a value of another type is converted as `AsyncSession.get`
        does.
        """
        columns = inspect(self.model).primary_key
        return (
            select(self.model)
            .where(*(column == literal(value, column.type) for column, value in zip(columns, primary_key, strict=True)))
            .options(*options)
        )

    def _reload_statement(self, primary_key: Sequence[object]) -> Select[ModelType]:
        """
        Return a select of the row with `primary_key` that applies `select_options` and `populate_existing`.

        For what decides about rights, which may go by related rows: every row that the options reach is read again,
        also when the session holds it. That unloads what the options do not name from each of them, and, with
        autoflush off, overwrites their pending changes.
        """
        return self._row_statement(primary_key, self.select_options).execution_options(populate_existing=True)

    def _check_field(self, use: str, field: str) -> None:
        """
        Refuse a field that clients may not `use`, for a ``filter`` or a ``sort``.

        A class that has no `list_allowed_fields` allows none, which its developer may not know: that logs a warning.

        Raises:
            BadRequestError: If the field is not allowed. The text is for the client, so it does not say whether the
                model has a column of the name.

        """
        if field in self._list_allowed_fields:
            return
        if self.list_allowed_fields is None:
            logger.warning(
                "{} has no list_allowed_fields, so clients can filter and sort by no field: set it to the names of "
                "those that they may use, or to kwik.crud.ALL_FIELDS",
                type(self).__name__,
            )
        msg = f"Invalid {use} field '{field}'"
        raise BadRequestError(msg)

    def not_found_error(self, entity_id: PkType) -> KwikError:
        """
        Return the error for an entity ID that no row has. `get_if_exist` raises it, and what goes through that.

        Override it for an error or a text of your own.
        """
        return EntityNotFoundError(detail=f"Entity [{self.model.__tablename__}] with id={entity_id} does not exist")

    async def _all(self, statement: Select[ModelType], context: Ctx) -> list[ModelType]:
        """
        Run `statement`, a select of the model's rows, and return each row's object once.

        Every select of whole rows the class runs goes through it, so a subclass can override it to load what the
        objects need with the same statement, or to narrow it. Then each call that reads a row goes through it, also
        one that wants the object as the session has it, and a row that it leaves out is not found. Not the one that
        reads what an update replaces: none of these rows may be missing.

        Before a write the statement has the ``select_options``, as in `get`. A second one, if the write needs something
        else, does not have them, and neither has a call with ``options`` of its own: an override that looks at what
        they load adds them to the statement.

        An override may read ``context.user`` before its statement, to narrow it. There may be none: kwik reads the
        account with a context without a user where it authenticates somebody. When `get` or `update` reads the row
        of that very user, its object has nothing loaded from the statement on, until the row has come. So an override
        that reads the user **after** its statement fails when that user is the row and no row has come: take what you
        need of the user into a variable before.
        """
        return list((await context.session.scalars(statement)).unique().all())

    async def _read_with(
        self, db_obj: ModelType, options: Sequence[ExecutableOption], context: Ctx
    ) -> ModelType | None:
        """Read the row of an object that has one again, with `options`, or return None if no row comes."""
        identity = inspect(db_obj).identity
        statement = self._row_statement(identity, options)  # type: ignore[arg-type]
        # Not `db_obj` itself, which may be of another session: this one reads its own object of the row.
        held = held_object(context.session, self.model, identity)  # type: ignore[arg-type]
        return await read_again(context.session, held, statement, lambda each: self._all(each, context))

    async def _reload(self, db_obj: ModelType, context: Ctx) -> ModelType:
        """Reload a flushed object with `select_options`, loading its database-generated columns."""
        reloaded = await self._read_with(db_obj, self.select_options, context)
        if reloaded is None:
            msg = "No row was found when one was required"
            raise NoResultFound(msg)
        return reloaded

    async def get(
        self, *, entity_id: PkType, context: Ctx, options: Sequence[ExecutableOption] | None = None
    ) -> ModelType | None:
        """
        Get single record by primary key entity ID.

        An ID that the column of the primary key cannot hold has no record: the answer is None, without a query.

        ``options`` are loader options for this call, in place of ``select_options``. An empty tuple loads nothing but
        the row. The criteria of ``select_options`` count all the same.

        Without any options an object the session already holds is returned without a query, unless a class has replaced
        `_all`, which then says whether the row is there. With them, the row is selected with the options, and a held
        object is read again, so that it matches the row. A loaded relationship that the options do not name is
        unloaded, as `update` describes. The held object's pending changes are flushed first. With autoflush off, and
        inside of a flush, as in a ``before_flush`` handler, a held object that has some is not read again: it keeps
        them and its other values, and gets what the options load and it does not have. When no row is found, the held
        object keeps what it had. With an empty tuple and a criteria the database is asked whether the row is there, and
        a held object is returned as it is.

        Only this row is read again. Another object of the session keeps its columns, also when somebody else has
        changed its row since, and what it has loaded: ``await session.refresh(other)`` reads its columns again, and
        unloads its relationships. An ID of another type finds the held object where Python converts it, as ``"7"`` for
        7. Otherwise, as with a date that is given as a text, the object gets what the options load and is not read
        again.

        A subclass that reads the row another way overrides `_get`, and may differ from this: `CRUDRoles` leaves a held
        role as it is and refreshes only its ``user_count``.
        """
        return await self._get(entity_id, context, options=options)

    def _key_values(self, entity_id: object) -> Sequence[object]:
        """
        Return the values of a key in the order of its columns.

        A composite key is a tuple, or what else `AsyncSession.get` takes: a list, or a dict by the names of the
        attributes.
        """
        if isinstance(entity_id, dict):
            mapper = inspect(self.model)
            return [entity_id.get(mapper.get_property_by_column(column).key) for column in mapper.primary_key]
        return entity_id if isinstance(entity_id, (tuple, list)) else (entity_id,)

    async def _get(
        self, entity_id: PkType, context: Ctx, options: Sequence[ExecutableOption] | None = None
    ) -> ModelType | None:
        """Read the record with primary key `entity_id`, as `get` describes."""
        columns = inspect(self.model).primary_key
        # The session refuses a key with too many or too few values.
        if any(
            is_out_of_range(value, column.type)
            for value, column in zip(self._key_values(entity_id), columns, strict=False)
        ):
            return None
        given = None if options is None else tuple_of_options(options)
        wanted = self._with_criteria(given)
        # An `_all` of the application may leave rows out, and the session alone does not ask it.
        if not wanted and self._is_kwiks_own("_all"):
            return await context.session.get(self.model, entity_id)
        key = self._key_values(entity_id)
        statement = self._row_statement(key, wanted)
        # A call that asks for nothing wants the object as the session has it, if the criteria and `_all` let the row
        # pass.
        held = None if given == () or not wanted else held_object(context.session, self.model, key)
        return await read_again(context.session, held, statement, lambda each: self._all(each, context))

    async def get_multi(
        self,
        *,
        skip: int = 0,
        limit: int = 100,
        sort: ParsedSortingQuery | None = None,
        context: Ctx,
        **filters: str | float | bool,
    ) -> tuple[int, list[ModelType]]:
        """
        Get multiple records with pagination, filtering, and sorting: one statement counts, one reads the page.

        For a list of some of the rows, or with a search, see `paginate`: ``paginate(select(Model), search=...)``. A
        ``search`` that is given here is the name of a filter.

        Raises:
            BadRequestError: If a filter or the sort names a field that `list_allowed_fields` does not allow, or if
                the value of a filter cannot be read as the type of its column, or is out of the range of it

        """
        return await self._list_page(
            select(self.model), filters, search=None, skip=skip, limit=limit, sort=sort, context=context
        )

    async def paginate(  # noqa: PLR0913
        self,
        statement: Select[ModelType],
        /,
        *,
        skip: int = 0,
        limit: int | None = 100,
        sort: ParsedSortingQuery | None = None,
        search: str | None = None,
        context: Ctx,
        **filters: str | float | bool | None,
    ) -> tuple[int, list[ModelType]]:
        """
        Return how many rows `statement` selects, and a page of them, by the rules of `get_multi`.

        The statement is a select of the model, which says what is in the list::

            in_store = select(Stock.product_id).where(Stock.store_id == store_id)
            await self.paginate(select(Product).where(Product.id.in_(in_store)), context=context, **query)

        It has to give each row once. A join that repeats rows makes the total and the pages wrong, so ask for a
        condition on other rows with ``in_`` or ``exists()``.

        An order of the statement counts when there is no `sort`, before `list_default_sort`; the primary key comes
        after either. Its loader options stay beside those of the class for lists, and can load what these do not.
        SQLAlchemy refuses to load a relationship in two ways. The total does not see a ``with_loader_criteria`` of the
        statement, only one of the class: a condition goes into ``where``. Without a `limit` the page has every row.

        With a `search` the rows have its text in one of the `list_search_fields`, whatever the case. The spaces around
        it do not count, and when nothing is left there is no search. No character is a wildcard.

        Raises:
            BadRequestError: As `get_multi`, and if there is a `search` and the class has no `list_search_fields`
            TypeError: If the statement selects anything else than the model, or if it has a ``LIMIT``, an ``OFFSET``,
                a ``DISTINCT`` or a ``FOR UPDATE``

        """
        name = self.model.__name__
        selected = statement.column_descriptions if isinstance(statement, Select) else ()
        if len(selected) != 1 or selected[0]["expr"] is not self.model:
            msg = f"paginate needs a select of {name} and of nothing else: use filtered for another one"
            raise TypeError(msg)
        if cuts_or_merges_rows(statement):
            mapper = inspect(self.model)
            key = mapper.get_property_by_column(mapper.primary_key[0]).key
            msg = (
                "paginate cuts the pages itself, and sorts by what the statement does not select: put its LIMIT, "
                f"OFFSET or DISTINCT into a condition, as {name}.{key}.in_(...)"
            )
            raise TypeError(msg)
        if locks_rows(statement):
            msg = "paginate counts every row that matches, and would lock them all: lock those of the page afterwards"
            raise TypeError(msg)
        return await self._list_page(
            statement, filters, search=search, skip=skip, limit=limit, sort=sort, context=context
        )

    def filtered[*Selected](
        self, statement: Select[*Selected], /, *, search: str | None = None, **filters: str | float | bool | None
    ) -> Select[*Selected]:
        """
        Return `statement` with the search and the filters of a list, checked as `paginate` does, and send nothing.

        For every match without a page. The statement selects from the model, whatever it takes of it::

            ids = await context.session.scalars(crud.filtered(select(Product.id), search=search, status="active"))

        The ``with_loader_criteria`` of the class for lists go with the statement, also into another one, which takes
        the options of a statement inside of it away: what those for the model say is a condition in ``WHERE`` too. A
        criteria on another class is an option alone.

        For a model with two tables, as a subclass with one of its own has them, SQLAlchemy may refuse the statement
        inside of one that selects from the model too, "due to auto-correlation". Then say that it takes nothing from
        that one: ``filtered(select(Crate.id).correlate(None))``.

        Raises:
            BadRequestError: As `paginate`, for the search and the filters
            TypeError: If a criteria limits the model, and the statement is no select, does not select from the model
                itself, as with an alias of it, or does not select from a table that the criteria name

        """
        return self._list_narrow(self._with_limits(statement), filters, search)

    def _with_limits[*Selected](self, statement: Select[*Selected]) -> Select[*Selected]:
        """Return `statement` with the criteria of the lists, and what those for the model say as conditions."""
        criteria = criteria_of(self._options_of_lists())
        if not criteria:
            return statement
        conditions = [condition_of(each, self.model) for each in criteria if limits(each, self.model)]
        # The options are for the other classes of the statement, which a condition would join to it crosswise.
        if not conditions:
            return statement.options(*criteria)
        limited = with_conditions(statement, self.model, conditions, caller=f"{type(self).__name__}.filtered")
        return limited.options(*criteria)

    async def _list_page(  # noqa: PLR0913
        self,
        statement: Select[ModelType],
        filters: Mapping[str, object],
        *,
        search: str | None,
        skip: int,
        limit: int | None,
        sort: ParsedSortingQuery | None,
        context: Ctx,
    ) -> tuple[int, list[ModelType]]:
        """
        Count the rows of `statement` that the `filters` and the `search` leave, and read a page of them.

        `get_multi` calls this and not `paginate`, which a class of an application may have had before kwik.
        """
        options = self._options_of_lists()
        matching = self._list_narrow(statement.options(*options), filters, search)
        if sort:
            ordered = matching.order_by(None).order_by(*(self._list_order(*wanted) for wanted in sort))
        else:
            ordered = matching.order_by(*(self._list_term(*wanted) for wanted in self.list_default_sort))
        # Rows with the same values have an order too, or a page could repeat or leave out one of them
        ordered = ordered.order_by(*self._rest_of_the_key(sort or self.list_default_sort))

        await self._check_addresses(filters, context)
        total = select(func.count()).select_from(matching.order_by(None).subquery())
        # Of the options, only these change which rows there are, and a statement gives none to the one around it.
        count = await context.session.execute(total.options(*criteria_of(options)))
        return count.scalar() or 0, await self._all(ordered.offset(cap_rows(skip)).limit(cap_rows(limit)), context)

    async def _check_addresses(self, filters: Mapping[str, object], context: Ctx) -> None:
        """
        Ask PostgreSQL whether the texts for columns of network addresses are any, each with a small statement.

        An error of the list itself could be one of the application's own statement, and would end the transaction.

        Raises:
            BadRequestError: If one is none

        """
        types = {name: getattr(self._list_value_of(name), "type", NULLTYPE) for name in filters}
        addresses = [
            (column_type, filters[name])
            for name, column_type in types.items()
            if isinstance(filters[name], str) and is_address(column_type)
        ]
        if not addresses:
            return
        session, bound = context.session, {"mapper": inspect(self.model)}
        # Not in the `try`: what waits in the session may have an error of its own.
        await session.flush()
        connection = await (await session.connection(bind_arguments=bound)).get_raw_connection()
        # Then an error ends nothing, and PostgreSQL has no savepoints.
        is_in_autocommit = getattr(connection.driver_connection, "autocommit", False)
        for column_type, value in addresses:
            question = select(cast(null(), column_type) == value)
            try:
                async with nullcontext() if is_in_autocommit else session.begin_nested():
                    await session.execute(question, bind_arguments=bound)
            except DataError:
                msg = f"Invalid filter value {value!r}"
                raise BadRequestError(msg) from None

    def _list_term(self, name: str, direction: str) -> ColumnElement[Any]:
        """Return the order by a field of a list."""
        value = self._list_value_of(name)
        return value.asc() if direction == "asc" else value.desc()

    def _list_order(self, name: str, direction: str) -> ColumnElement[Any]:
        """
        Return the order by a field that a client has named.

        Raises:
            BadRequestError: If the field is not allowed, or if it has no order: a column of JSON, or a hybrid property
                whose comparator does not define it or that gives no expression for the class

        """
        self._check_field("sort", name)
        msg = f"Invalid sort field '{name}'"
        try:
            column_type = getattr(self._list_value_of(name), "type", NULLTYPE)
            term = self._list_term(name, direction)
        except AttributeError, NotImplementedError:
            raise BadRequestError(msg) from None
        if has_no_order(column_type):
            raise BadRequestError(msg)
        return term

    def _list_narrow[*Selected](
        self, statement: Select[*Selected], filters: Mapping[str, object], search: str | None
    ) -> Select[*Selected]:
        """Return `statement` with the `filters` and the `search`, which clients may have given."""
        for name, value in filters.items():
            self._check_field("filter", name)
            field = self._list_value_of(name)
            if isinstance(value, str) and not is_compared_with_text(getattr(field, "type", NULLTYPE)):
                msg = f"Invalid filter field '{name}'"
                raise BadRequestError(msg)
            statement = statement.where(field == _coerce_filter_value(field, value))
        text = (search or "").strip()
        return statement.where(self._list_has_text(text)) if text else statement

    def _list_has_text(self, text: str) -> ColumnElement[bool]:
        """
        Return the condition that `text` is in one of the `list_search_fields`.

        Raises:
            BadRequestError: If the class has none, which its developer may not know: that logs a warning. Or if the
                text has a NUL, which no text of PostgreSQL has.

        """
        if not self.list_search_fields:
            logger.warning(
                "{} has no list_search_fields, so its lists have no search: set it to the fields to look in",
                type(self).__name__,
            )
            msg = "This list has no search"
            raise BadRequestError(msg)
        if "\0" in text:
            msg = "Invalid search"
            raise BadRequestError(msg)
        # As a plain text: a type of the application's own would convert the text to look for as it does a whole value.
        fields = (type_coerce(self._list_value_of(name), String) for name in self.list_search_fields)
        return or_(*(field.icontains(text, autoescape=True) for field in fields))

    def _list_value_of(self, name: str) -> SQLColumnExpression[Any]:
        """Return what a field of a list is in a statement: a name that `_check_field` or the class has let pass."""
        expression = self.list_expressions.get(name)
        return getattr(self.model, name) if expression is None else expression

    def _rest_of_the_key(self, sort: Sequence[tuple[str, str]]) -> list[ColumnElement]:
        """Return the columns of the primary key that `sort` does not name, in ascending order."""
        mapper = inspect(self.model)
        named = {field for field, _ in sort}
        return [
            column.asc()
            for column in mapper.primary_key
            if not named or mapper.get_property_by_column(column).key not in named
        ]

    async def get_if_exist(
        self, *, entity_id: PkType, context: Ctx, options: Sequence[ExecutableOption] | None = None
    ) -> ModelType:
        """Get record by entity ID, as `get` does, or raise `EntityNotFoundError` if it doesn't exist."""
        r = await self.get(entity_id=entity_id, context=context, options=options)
        if r is None:
            raise self.not_found_error(entity_id)
        return r

    async def _row_to_write(self, entity_id: PkType, context: Ctx, needed: Sequence[ExecutableOption]) -> ModelType:
        """
        Return the row that a write is for, found as `get_if_exist` finds it, with what the options `needed` load.

        Where an application has replaced a method that finds it, the method may refuse the row by something that the
        ``select_options`` load. Without them it would see nothing there, and let the row through without an error. So
        it gets the row with them, and with them alone: `needed` may name the same relationship with another
        condition, or in another way, which SQLAlchemy refuses in one statement. They are read after it, then.

        Raises:
            KwikError: That of `not_found_error`, if there is no such row

        """
        if self._is_kwiks_own("get", "get_if_exist", "_get", "_all"):
            return await self.get_if_exist(entity_id=entity_id, context=context, options=needed)
        found = await self.get_if_exist(entity_id=entity_id, context=context)
        # Such a method may also return a new object, which has no row to read.
        if all(each in self.select_options for each in needed) or not inspect(found).has_identity:
            return found
        row = await self._read_with(found, self._with_criteria(needed), context)
        if row is None:
            raise self.not_found_error(entity_id)
        return row

    @asynccontextmanager
    async def _write_row(self, context: Ctx) -> AsyncGenerator[None]:
        """Run the block, which writes a row, and flush the session at its end, as `refuse_duplicates` says."""
        if self.refuse_duplicates:
            async with refuse_duplicate(context.session, self.model):
                yield
            return
        yield
        await context.session.flush()

    async def _insert_row(self, values: Mapping[str, object], context: Ctx) -> ModelType:
        """Add a row with `values`, which name its creator if the model keeps one, and return it reloaded."""
        data = dict(values) | who_writes("creator_user_id", kept=self.record_creator_user_id, context=context)

        async with self._write_row(context):
            db_obj = self.model(**data)
            context.session.add(db_obj)

        return await self._reload(db_obj, context)

    async def _read_replaced(
        self, db_obj: ModelType, names: Collection[str], context: Ctx
    ) -> tuple[LoaderCriteriaOption, ...]:
        """
        Read the rows of `db_obj` that setting `names` replaces, all of them, as `read_whole` does.

        Return the criteria that have to count while they are replaced, for the rows behind them. Without any such rows
        nothing is read, and there are none.

        Raises:
            TypeError: If the options of the class hide some of them or leave them out. Nothing is flushed then, and
                none of them is read

        """
        replaced = replaced_by(type(db_obj), names)
        if not replaced:
            return ()
        options = (*self._with_criteria(None), *self._options_before_update())
        criteria = criteria_of(options)
        narrowed = {relationship for option in options for relationship in narrowed_by(option)}
        for name, relationship in replaced.items():
            target = relationship.property.mapper.class_
            # Also one that SQLAlchemy would not apply there: what the class means to hide is not deleted unseen.
            if any(limits(each, target) for each in criteria):
                msg = (
                    f"{type(self).__name__} cannot replace '{name}': a with_loader_criteria of its options hides rows "
                    f"of {target.__name__}, which would stay behind or be deleted"
                )
                raise TypeError(msg)
            if relationship.property in narrowed:
                msg = (
                    f"{type(self).__name__} cannot replace '{name}': an and_() in its options leaves out rows of "
                    f"{target.__name__}, which would be deleted unseen"
                )
                raise TypeError(msg)
        # The mapping may load rows behind them with the same read, and the criteria count for those too.
        with criteria_count_in_relationships(context.session, criteria):
            await read_whole(context.session, db_obj, replaced.values())
        return criteria

    async def _change_row(self, db_obj: ModelType, values: Mapping[str, object], context: Ctx) -> ModelType:
        """Set `values` on a row, and who has changed it if the model keeps that, and return it reloaded."""
        data = dict(values) | who_writes("last_modifier_user_id", kept=self.record_modifier_user_id, context=context)
        # Before `_write_row`, which may flush: a `TypeError` of this comes before anything is written.
        criteria = await self._read_replaced(db_obj, data, context)

        with criteria_count_in_relationships(context.session, criteria):
            async with self._write_row(context):
                for name, value in data.items():
                    setattr(db_obj, name, value)
                context.session.add(db_obj)

        return await self._reload(db_obj, context)

    def _values_of_schema(self, obj_in: BaseModel, *, exclude_unset: bool) -> dict[str, Any]:
        """
        Return what `create` and `update` take from a schema, by name: here everything in its dump.

        The classes for users, roles and permissions take less, since their rows say what somebody may do.
        """
        return obj_in.model_dump(exclude_unset=exclude_unset)

    async def create(self, *, obj_in: CreateSchemaType, context: Ctx) -> ModelType:
        """
        Create new record from schema data, flush it, and return it reloaded with ``select_options``.

        A relationship that neither the options nor the mapping load is not loaded on the returned object.

        Raises:
            DuplicatedEntityError: If the class has ``refuse_duplicates``, and a row with the same unique values exists

        """
        return await self._insert_row(self._values_of_schema(obj_in, exclude_unset=False), context)

    async def create_from_values(self, *, values: Mapping[str, object], context: Ctx) -> ModelType:
        """
        Create new record from values by the names of the model's attributes, and do the rest as `create` does.

        For what the server decides, such as a position or a status, together with or without what a client has sent:
        an override of `create` can put the values together and hand them on. No schema checks them. It does not call
        `create`, so what an override of that does, such as hashing a password, does not happen here.

        Raises:
            TypeError: If the model does not have one of the names
            DuplicatedEntityError: As `create`

        """
        return await self._insert_row(values, context)

    def _filters_to_try(self, filters: dict[str, str]) -> list[dict[str, str]]:
        """Return the filters to look for a row with, one after the other until one finds it: here `filters` alone."""
        return [filters]

    async def _find_by_filters(self, filters: dict[str, str], context: Ctx) -> ModelType | None:
        """Return the row that `filters` find, as `create_if_not_exist` describes, or None when there is none."""
        for wanted in self._filters_to_try(filters):
            stmt = select(self.model).options(*self._with_criteria(None))
            for key, value in wanted.items():
                attribute = getattr(self.model, key)
                stmt = stmt.where(attribute == _coerce_filter_value(attribute, value))
            found = one_or_none(await self._all(stmt, context))
            if found is not None:
                return found
        return None

    async def create_if_not_exist(
        self,
        *,
        obj_in: CreateSchemaType,
        context: Ctx,
        filters: dict[str, str],
        raise_on_error: bool = False,
    ) -> ModelType:
        """
        Create record if it doesn't exist, or return existing record; either comes with ``select_options`` loaded.

        The lookup applies ``select_options`` and, unlike `get`, reads nothing again: a found row that the session
        already holds gets the attributes the options load that it had not loaded, and keeps the attributes it had
        loaded as they were.

        The lookup runs again when `create` raises ``DuplicatedEntityError`` for what another transaction has created
        since: a name in `crud_roles` and `crud_permissions`, an email in `crud_users`.

        Raises:
            DuplicatedEntityError: If the record exists and ``raise_on_error`` is set, or if `create` raises it for a
                record that the filters do not find

        """
        obj_db = await self._find_by_filters(filters, context)
        if obj_db is None:
            try:
                return await self.create(obj_in=obj_in, context=context)
            except DuplicatedEntityError:
                obj_db = await self._find_by_filters(filters, context)
                if obj_db is None:
                    raise
        if raise_on_error:
            raise DuplicatedEntityError
        return obj_db

    async def update(self, *, entity_id: PkType, obj_in: UpdateSchemaType, context: Ctx) -> ModelType:
        """
        Update existing record by entity ID, flush it, and return it reloaded with ``select_options``.

        The record is fetched through ``get_if_exist``, so a subclass that overrides it (to scope the rows, for
        example) scopes ``update`` too. That fetch loads the ``update_options``, and without any it takes an object
        that the session holds as it is. Where a subclass has replaced `get`, `get_if_exist`, `_get` or `_all`, it loads
        the ``select_options``, as `get` does, and a second one the ``update_options``.

        When the update sets a collection, or the object of a one-to-one, every old row behind it is read first and
        then goes or loses its foreign key, as the mapping says, also when the session holds only some. What waits in
        the session is flushed before that, also with autoflush off. What one of the old rows has loaded itself is
        taken as the session has it. A row behind them that a criteria of ``select_options`` or ``update_options``
        hides is not deleted unseen: if it refers to one that goes, and the database does not delete it by an
        ``ON DELETE``, the database refuses the update, with an ``IntegrityError``.

        The reload unloads every relationship of the object that was loaded before, except those that
        ``select_options`` name or that the mapping itself loads. So name all that you read after the update in
        ``select_options``, or load it again with a select that has the loader option. The other objects of the session
        stay as they are, also those in the relationships that the options name: with ``selectinload(User.roles)``
        alone, a role that the session held with its permissions still has them, and one that it did not hold comes
        without.

        Raises:
            DuplicatedEntityError: As `create`
            NoResultFound: If the options leave the row out after the update, as a ``with_loader_criteria`` may for the
                new values. The update is flushed then. Also if the update sets a collection and the row is gone
            TypeError: If the update sets a collection of which a ``with_loader_criteria`` or an ``and_()`` in
                ``select_options`` or ``update_options`` leaves rows out; nothing is changed then

        """
        db_obj = await self._row_to_write(entity_id, context, self._options_before_update())
        # Check the class, not the object: reading an unloaded attribute of the object would load it, which an
        # async session cannot do implicitly. Setting it needs no load.
        mapped_class = type(db_obj)
        data = self._values_of_schema(obj_in, exclude_unset=True)
        return await self._change_row(
            db_obj, {name: value for name, value in data.items() if hasattr(mapped_class, name)}, context
        )

    async def update_from_values(self, *, entity_id: PkType, values: Mapping[str, object], context: Ctx) -> ModelType:
        """
        Update existing record from values by the names of the model's attributes, and do the rest as `update` does.

        It is to `update` what `create_from_values` is to `create`. A name that the model does not have is a mistake of
        the caller here, where `update` passes over a field of the schema that is no column.

        Raises:
            TypeError: If the model does not have one of the names, and as `update`; nothing is changed then
            DuplicatedEntityError: As `create`

        """
        db_obj = await self._row_to_write(entity_id, context, self._options_before_update())
        unknown = sorted(name for name in values if not hasattr(type(db_obj), name))
        if unknown:
            msg = f"{type(db_obj).__name__} has no {', '.join(map(repr, unknown))}"
            raise TypeError(msg)
        return await self._change_row(db_obj, values, context)

    async def delete(self, *, entity_id: PkType, context: Ctx, options: Sequence[ExecutableOption] = ()) -> ModelType:
        """
        Delete record by entity ID and return the deleted object.

        The object has its columns, and what ``options`` load. Without any, no relationship is loaded for the caller:
        an answer that shows one needs ``options=self.select_options``. The row is found as `update` finds it.

        The mapping says which rows go along. Behind the relationships of the row itself all of them do, also when the
        session holds only some, or the ``options`` load only some: a collection that the object has loaded is read
        again, and so is a many-to-one that goes along. What one of these rows has loaded itself is taken as the
        session has it.

        A row behind the relationships of the row itself that a criteria of ``select_options`` hides is not deleted
        unseen, unless it is one to which the row refers and something else still holds its object. If it refers to the
        row, and the database does not delete it by an ``ON DELETE``, the database refuses the deletion, with an
        ``IntegrityError``.
        """
        given = tuple_of_options(options)
        obj = await self._row_to_write(entity_id, context, given)
        # The options may load a part, and a class may leave a held object as it is, as that for roles does. So the
        # deletion never goes by what is loaded.
        shown = await forget_collections(context.session, obj)
        if not given:
            # Nobody has asked for these rows. Kept, they would keep what each of them has loaded, perhaps a part.
            shown.clear()
        with criteria_count_in_relationships(context.session, criteria_of(self.select_options)):
            await context.session.delete(obj)
            await context.session.flush()
        for name, value in shown.items():
            set_committed_value(obj, name, value)
        return obj


note_kwiks_own(AutoCRUD)
