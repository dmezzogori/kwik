"""Pagination query dependency for FastAPI endpoints."""

from __future__ import annotations

from typing import Annotated, Final, TypedDict

from fastapi import Depends, HTTPException, Query, Request, status

DEFAULT_PAGINATION_MAX_LIMIT: Final[int] = 1000
"""Largest ``limit`` accepted when the application has no ``PAGINATION_MAX_LIMIT`` setting."""

# Largest value PostgreSQL accepts for OFFSET and LIMIT (bigint).
_MAX_ROW_COUNT: Final[int] = 2**63 - 1


class _PaginationParameters(TypedDict):
    """Type definition for parsed pagination query parameters."""

    skip: int
    limit: int


async def _parse_pagination_parameters(
    request: Request,
    skip: Annotated[int, Query(ge=0, le=_MAX_ROW_COUNT)] = 0,
    limit: Annotated[int, Query(ge=0, le=_MAX_ROW_COUNT)] = 100,
) -> _PaginationParameters:
    """
    Paginated query parameter parser, to be used as endpoint dependency.

    ``skip`` and ``limit`` must not be negative, and ``limit`` must not exceed the
    application's ``PAGINATION_MAX_LIMIT`` setting, so one request cannot read a whole table.

    Raises:
        HTTPException: 422 if ``limit`` is larger than the maximum.

    """
    settings = getattr(request.app.state, "settings", None)
    max_limit = getattr(settings, "PAGINATION_MAX_LIMIT", DEFAULT_PAGINATION_MAX_LIMIT)
    if limit > max_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"limit must not exceed {max_limit}",
        )
    return _PaginationParameters(skip=skip, limit=limit)


Pagination = Annotated[_PaginationParameters, Depends(_parse_pagination_parameters)]

__all__ = ["Pagination"]
