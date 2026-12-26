"""Sorting query dependency for FastAPI endpoints."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import Depends

from kwik.exceptions import BadRequestError

_SORT_FIELD = re.compile(r"(\w+)(?::(asc|desc))?")

ParsedSortingQuery = list[tuple[str, str]]


async def _parse_sorting_query(sorting: str | None = None) -> ParsedSortingQuery:
    """
    Sorting query parameter parser, to be used as endpoint dependency.

    The sorting parameter is a comma-separated list of fields to sort by.
    Each field can be postfixed with a colon and a direction ("asc" or "desc").
    If no direction is specified, "asc" is assumed. Spaces around a part and empty parts are passed over.

    Example:
    >>> await _parse_sorting_query("id:desc,created_at")
    [("id", "desc"), ("created_at", "asc")]

    Raises:
        BadRequestError: If a part is anything else, such as ``-name`` or ``name:DESC``.

    """
    sort = []
    for part in filter(None, map(str.strip, (sorting or "").split(","))):
        found = _SORT_FIELD.fullmatch(part)
        if found is None:
            msg = f"Invalid sorting '{part}'"
            raise BadRequestError(msg)
        field, direction = found.groups()
        sort.append((field, direction or "asc"))
    return sort


Sorting = Annotated[ParsedSortingQuery, Depends(_parse_sorting_query)]

__all__ = ["ParsedSortingQuery", "Sorting"]
