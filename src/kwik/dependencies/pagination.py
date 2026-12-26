"""Pagination query dependency for FastAPI endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Final, TypedDict

from fastapi import Depends, HTTPException, Query, Request, status

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

DEFAULT_PAGINATION_MAX_LIMIT: Final[int] = 1000
"""Largest ``limit`` accepted when the application has no ``PAGINATION_MAX_LIMIT`` setting."""

# Largest value PostgreSQL accepts for OFFSET and LIMIT (bigint).
_MAX_ROW_COUNT: Final[int] = 2**63 - 1


# How many rows a request gets that does not say how many.
_DEFAULT_LIMIT: Final[int] = 100


class PaginationParameters(TypedDict):
    """What `Pagination`, and the dependency of `bounded_pagination`, give an endpoint."""

    skip: int
    limit: int


async def _parse_pagination_parameters(
    request: Request,
    skip: Annotated[int, Query(ge=0, le=_MAX_ROW_COUNT)] = 0,
    limit: Annotated[int, Query(ge=0, le=_MAX_ROW_COUNT)] = _DEFAULT_LIMIT,
) -> PaginationParameters:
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
    return PaginationParameters(skip=skip, limit=limit)


def bounded_pagination(
    *, max_limit: int, default_limit: int | None = None
) -> Callable[..., Awaitable[PaginationParameters]]:
    """
    Return a dependency that reads ``skip`` and ``limit`` as `Pagination` does, with a bound of its own.

    For a route that may give more rows than the others, or fewer: ``max_limit`` counts in the place of the setting
    ``PAGINATION_MAX_LIMIT``. It is in the OpenAPI document, where the setting is not::

        Exported = Annotated[PaginationParameters, Depends(bounded_pagination(max_limit=5000))]

    A request without a ``limit`` gets ``default_limit``: unless it is given, 100, or ``max_limit`` if that is lower.

    Raises:
        ValueError: If ``max_limit`` is not positive, or ``default_limit`` is negative or above it.

    """
    default = min(_DEFAULT_LIMIT, max_limit) if default_limit is None else default_limit
    if max_limit < 1 or not 0 <= default <= max_limit:
        msg = f"max_limit must be positive, and default_limit between 0 and it: not {max_limit} and {default_limit}"
        raise ValueError(msg)

    # The bounds are no annotations: FastAPI could not read the names of this function in those.
    async def parse_bounded_pagination(
        skip: int = Query(default=0, ge=0, le=_MAX_ROW_COUNT),
        limit: int = Query(default=default, ge=0, le=max_limit),
    ) -> PaginationParameters:
        return PaginationParameters(skip=skip, limit=limit)

    return parse_bounded_pagination


Pagination = Annotated[PaginationParameters, Depends(_parse_pagination_parameters)]

__all__ = ["Pagination", "PaginationParameters", "bounded_pagination"]
