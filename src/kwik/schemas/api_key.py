"""Pydantic schemas for API keys."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field
from pydantic.types import StringConstraints

from .mixins import ORMMixin


def _check_name(value: str) -> str:
    """Refuse a NUL, which no text of PostgreSQL has."""
    if "\0" in value:
        msg = "must not contain a NUL character"
        raise ValueError(msg)
    return value


def _check_expiry(value: datetime) -> datetime:
    """Refuse a time that has passed."""
    if value <= datetime.now(UTC):
        msg = "must be in the future"
        raise ValueError(msg)
    return value


class ApiKeyDefinition(BaseModel):
    """Schema for issuing an API key."""

    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255), AfterValidator(_check_name)
    ]
    expires_at: Annotated[AwareDatetime, AfterValidator(_check_expiry)] | None = None


class ApiKeyProfile(ORMMixin):
    """Schema for an API key, without the key and without its hash."""

    user_id: int
    name: str
    prefix: str
    key_suffix: str
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime


class ApiKeyIssued(BaseModel):
    """Schema for an API key that was just issued: the only answer that has the key itself."""

    api_key: ApiKeyProfile
    key: str = Field(repr=False)

    model_config = ConfigDict(from_attributes=True)
