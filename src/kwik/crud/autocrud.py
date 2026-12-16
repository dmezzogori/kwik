"""Complete CRUD operations class for database models."""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING, ClassVar, get_args

from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import func, inspect, select

from kwik.exceptions import DuplicatedEntityError, EntityNotFoundError
from kwik.models import Base

from .context import Context, UserCtx

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.dependencies.sorting_query import ParsedSortingQuery


# Parts of a column name that mark it as holding a secret. Without an explicit
# ``list_allowed_fields`` such columns cannot be filtered or sorted on: an equality filter or
# an ordering on a secret lets a client that can list the model work its value out.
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
        ValueError: If the string cannot be read as the column's type.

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
        raise ValueError(msg) from None


def sort_query[ModelType: Base](
    *, model: type[ModelType], stmt: Select[tuple[ModelType]], sort: ParsedSortingQuery
) -> Select[tuple[ModelType]]:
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
        ValueError: If a field is not a mapped column of `model`.

    """
    mapper_columns = inspect(model).columns
    order_by = []
    for attr, order in sort:
        if attr not in mapper_columns:
            msg = f"Invalid sort field '{attr}' for model {model.__name__}"
            raise ValueError(msg)
        model_attr = getattr(model, attr)
        if order == "asc":
            order_by.append(model_attr.asc())
        else:
            order_by.append(model_attr.desc())
    return stmt.order_by(*order_by)


def _sort_query[ModelType: Base](
    *, model: type[ModelType], stmt: Select[tuple[ModelType]], sort: ParsedSortingQuery
) -> Select[tuple[ModelType]]:
    """Apply `sort_query`; deprecated alias kept for callers of the former private name, removed in kwik 2.0."""
    warnings.warn(
        "kwik.crud.autocrud._sort_query is deprecated: use kwik.crud.sort_query; the alias is removed in kwik 2.0",
        DeprecationWarning,
        stacklevel=2,
    )
    return sort_query(model=model, stmt=stmt, sort=sort)


class NoDatabaseConnectionError(Exception):
    """Raised when no database connection is available."""


class AutoCRUD[Ctx: Context, ModelType: Base, CreateSchemaType: BaseModel, UpdateSchemaType: BaseModel, PkType]:
    """Complete CRUD implementation combining create, read, update, and delete operations."""

    model: type[ModelType]
    # Allowlist of fields exposed for list filtering/sorting. Unset, it is every mapped column
    # whose name does not suggest a secret (password, secret, token, hash); set it to be exact.
    list_allowed_fields: ClassVar[set[str] | None] = None
    # Loader options applied to the read paths (get/get_if_exist/get_multi),
    # e.g. undeferring column properties the read schema serializes.
    select_options: ClassVar[tuple[ExecutableOption, ...]] = ()

    def __init__(self) -> None:
        """
        CRUD object with default methods to Create, Read, Update, Delete (CRUD).

        The model type is automatically extracted from the generic type parameters.
        """
        # Extract model type from generic parameters
        bases = getattr(self, "__orig_bases__", None)
        if bases is not None:
            args = get_args(bases[0])
            if args:
                self.model = args[1]
            else:
                msg = "Model type must be specified via generic type parameters: AutoCRUD[Model, Create, Update]"
                raise ValueError(msg)
        else:
            msg = "Model type must be specified via generic type parameters: AutoCRUD[Model, Create, Update]"
            raise ValueError(msg)

        # Check for audit trail fields using SQLAlchemy introspection
        model_columns = inspect(self.model).columns
        self.record_creator_user_id = "creator_user_id" in model_columns
        self.record_modifier_user_id = "last_modifier_user_id" in model_columns

        # Determine allowed fields for list queries
        if self.list_allowed_fields is None:
            # default to all mapped columns, minus the ones that look like secrets
            self._list_allowed_fields = {name for name in model_columns.keys() if not _is_sensitive_column(name)}  # noqa: SIM118
        else:
            self._list_allowed_fields = set(self.list_allowed_fields)

        # Validate consistency: if model has audit fields, Context must be UserCtx
        if (self.record_creator_user_id or self.record_modifier_user_id) and bases is not None:
            # Extract Context type from generic parameters to validate it's UserCtx
            ctx_type = get_args(bases[0])[0] if get_args(bases[0]) else None
            if ctx_type is not UserCtx:
                msg = (
                    f"Model {self.model.__name__} has audit trail fields (creator_user_id/last_modifier_user_id) "
                    f"but Context parameter is {ctx_type.__name__ if ctx_type else 'unknown'}. "
                    f"Use UserCtx as the first generic parameter: AutoCRUD[UserCtx, {self.model.__name__}, ...] "
                    f"to ensure user information is available for audit trail functionality."
                )
                raise ValueError(msg)

    def get(self, *, entity_id: PkType, context: Ctx) -> ModelType | None:
        """Get single record by primary key entity ID."""
        return context.session.get(self.model, entity_id, options=self.select_options or None)

    def get_multi(
        self,
        *,
        skip: int = 0,
        limit: int = 100,
        sort: ParsedSortingQuery | None = None,
        context: Ctx,
        **filters: str | float | bool,
    ) -> tuple[int, list[ModelType]]:
        """Get multiple records with pagination, filtering, and sorting."""
        # Build base select statement
        stmt = select(self.model)
        if self.select_options:
            stmt = stmt.options(*self.select_options)

        # Apply filters if provided
        if filters:
            for key, value in filters.items():
                if key not in self._list_allowed_fields:
                    msg = f"Invalid filter field '{key}' for model {self.model.__name__}"
                    raise ValueError(msg)
                attribute = getattr(self.model, key)
                stmt = stmt.where(attribute == _coerce_filter_value(attribute, value))

        # Get count for pagination
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count = context.session.execute(count_stmt).scalar() or 0

        # Apply sorting if provided, otherwise default to primary key(s) ascending for stable pagination
        if sort:
            # Validate sort fields against allowlist
            for key, _ in sort:
                if key not in self._list_allowed_fields:
                    msg = f"Invalid sort field '{key}' for model {self.model.__name__}"
                    raise ValueError(msg)
            stmt = sort_query(model=self.model, stmt=stmt, sort=sort)
        else:
            pk_cols = inspect(self.model).primary_key
            if pk_cols:
                stmt = stmt.order_by(*[c.asc() for c in pk_cols])

        # Apply pagination and execute
        stmt = stmt.offset(skip).limit(limit)
        result = context.session.execute(stmt).scalars().all()

        return count, list(result)

    def get_if_exist(self, *, entity_id: PkType, context: Ctx) -> ModelType:
        """Get record by entity ID or raise NotFound exception if it doesn't exist."""
        r = self.get(entity_id=entity_id, context=context)
        if r is None:
            raise EntityNotFoundError(detail=f"Entity [{self.model.__tablename__}] with id={entity_id} does not exist")
        return r

    def create(self, *, obj_in: CreateSchemaType, context: Ctx) -> ModelType:
        """Create new record from schema data."""
        obj_in_data = obj_in.model_dump()

        if context.user is not None and self.record_creator_user_id:
            obj_in_data["creator_user_id"] = context.user.id

        db_obj = self.model(**obj_in_data)

        context.session.add(db_obj)
        context.session.flush()
        context.session.refresh(db_obj)

        return db_obj

    def create_if_not_exist(
        self,
        *,
        obj_in: CreateSchemaType,
        context: Ctx,
        filters: dict[str, str],
        raise_on_error: bool = False,
    ) -> ModelType:
        """Create record if it doesn't exist, or return existing record."""
        stmt = select(self.model)
        for key, value in filters.items():
            attribute = getattr(self.model, key)
            stmt = stmt.where(attribute == _coerce_filter_value(attribute, value))

        obj_db: ModelType | None = context.session.execute(stmt).scalar_one_or_none()
        if obj_db is None:
            obj_db = self.create(obj_in=obj_in, context=context)
        elif raise_on_error:
            raise DuplicatedEntityError
        return obj_db

    def update(self, *, entity_id: PkType, obj_in: UpdateSchemaType, context: Ctx) -> ModelType:
        """Update existing record by entity ID with new data."""
        db_obj = self.get_if_exist(entity_id=entity_id, context=context)
        update_data = obj_in.model_dump(exclude_unset=True)

        if context.user is not None and self.record_modifier_user_id:
            update_data["last_modifier_user_id"] = context.user.id

        for field in update_data:
            if hasattr(db_obj, field):
                setattr(db_obj, field, update_data[field])

        context.session.add(db_obj)
        context.session.flush()
        context.session.refresh(db_obj)

        return db_obj

    def delete(self, *, entity_id: PkType, context: Ctx) -> ModelType:
        """Delete record by entity ID and return the deleted object."""
        obj = self.get_if_exist(entity_id=entity_id, context=context)

        context.session.delete(obj)
        context.session.flush()
        return obj


__all__ = ["AutoCRUD", "NoDatabaseConnectionError"]
