"""Unified list query dependency combining pagination, sorting, and filters."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypedDict

from fastapi import Depends

from kwik.crud._query import LIST_PARAMETERS
from kwik.exceptions import BadRequestError

from .filter_query import Filters  # noqa: TC001
from .pagination import Pagination  # noqa: TC001
from .sorting_query import Sorting  # noqa: TC001

if TYPE_CHECKING:
    from .sorting_query import ParsedSortingQuery


class _ListQueryParameters(TypedDict, total=False):
    """Type definition for combined list query parameters."""

    skip: int
    limit: int
    sort: ParsedSortingQuery


async def _list_query(
    pagination: Pagination,
    sort: Sorting,
    filters: Filters,
) -> _ListQueryParameters:
    """
    Compose pagination, sorting, and filters into a single dict.

    Raises:
        BadRequestError: If a filter key is the name of another list parameter, which would
            replace it (``?filter_key=limit&value=...``).

    """
    for key in filters:
        if key in LIST_PARAMETERS:
            msg = f"Invalid filter field '{key}'"
            raise BadRequestError(msg)
    return {**pagination, "sort": sort, **filters}  # type: ignore[return-value]


ListQuery = Annotated[_ListQueryParameters, Depends(_list_query)]

__all__ = ["ListQuery"]
