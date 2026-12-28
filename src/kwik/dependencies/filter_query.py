"""Filter query dependency for FastAPI endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from fastapi.exceptions import RequestValidationError

from kwik.crud._query import LIST_PARAMETERS
from kwik.exceptions import BadRequestError


async def _filters(filter_key: str | None = None, value: str | None = None) -> dict[str, str]:
    """
    Filter query parameter parser, to be used as endpoint dependency.

    Raises:
        RequestValidationError: If one of the two is given without the other: without it nothing would be filtered.
        BadRequestError: If the key is the name of a parameter of a list, which would be given twice then
            (``?filter_key=limit&value=...``).

    """
    if filter_key is None and value is None:
        return {}
    if filter_key is None or value is None:
        missing = "filter_key" if filter_key is None else "value"
        # As FastAPI reports a parameter that is required.
        raise RequestValidationError(
            [{"type": "missing", "loc": ("query", missing), "msg": "Field required", "input": None}]
        )
    if filter_key in LIST_PARAMETERS:
        msg = f"Invalid filter field '{filter_key}'"
        raise BadRequestError(msg)
    return {filter_key: value}


Filters = Annotated[dict[str, str], Depends(_filters)]


__all__ = ["Filters"]
