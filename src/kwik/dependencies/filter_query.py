"""Filter query dependency for FastAPI endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from fastapi.exceptions import RequestValidationError


async def _filters(filter_key: str | None = None, value: str | None = None) -> dict[str, str]:
    """
    Filter query parameter parser, to be used as endpoint dependency.

    Raises:
        RequestValidationError: If one of the two is given without the other: without it nothing would be filtered.

    """
    if filter_key is None and value is None:
        return {}
    if filter_key is None or value is None:
        missing = "filter_key" if filter_key is None else "value"
        # As FastAPI reports a parameter that is required.
        raise RequestValidationError(
            [{"type": "missing", "loc": ("query", missing), "msg": "Field required", "input": None}]
        )
    return {filter_key: value}


Filters = Annotated[dict[str, str], Depends(_filters)]


__all__ = ["Filters"]
