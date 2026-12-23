"""
Names of roles and permissions in an update.

The schemas strip a name and put it in lower case, on the way in and on the way out, while a row may have been written
with another spelling. An update that sends back the name that it was shown does not change it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import BaseModel

__all__ = ["shown_name", "without_name"]


def shown_name(stored: str) -> str:
    """Return a stored name as the schemas show it."""
    return stored.strip().lower()


def without_name[Update: BaseModel](update: Update) -> Update:
    """Return `update` without its ``name``, so that the stored one stays as it is."""
    return type(update).model_construct(**update.model_dump(exclude_unset=True, exclude={"name"}))
