"""Pydantic schemas for orm and record info validation."""

from datetime import datetime  # noqa: TC003 - pydantic resolves annotations at runtime
from typing import Annotated, Self, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

_T = TypeVar("_T")


def _check_given[T](value: T | None) -> T:
    """Refuse a null that a client has sent. The default of a field that is left out is not checked."""
    if value is None:
        msg = "must not be null; leave the field out to keep its value"
        raise ValueError(msg)
    return value


# An alias of the old kind: pydantic gives one that is made with `type` a schema of its own in the OpenAPI document.
Given = Annotated[_T | None, AfterValidator(_check_given)]
"""A field of an update that a client may leave out, and for which it may not send a null: ``name: Given[str] = None``.

For a column that needs a value. The None says that the field was left out, and `AutoCRUD.update` does not write it.
For a column that may be null, write ``str | None``: there a null takes the value away."""


class ORMMixin(BaseModel):
    """Mixin providing ORM mode configuration and ID field for database schemas."""

    id: int

    model_config = ConfigDict(from_attributes=True)


class RecordInfoMixin(ORMMixin):
    """Mixin providing record creation and modification tracking fields."""

    creation_time: datetime
    last_modification_time: datetime | None = None
    creator_user_id: int
    last_modifier_user_id: int | None = None


class AtLeastOneFieldMixin(BaseModel):
    """Mixin that ensures at least one field is provided for update operations."""

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> Self:
        """Ensure at least one field is provided for update. A null that a client has sent is one."""
        if not self.model_fields_set:
            msg = "At least one field must be provided for update"
            raise ValueError(msg)
        return self
