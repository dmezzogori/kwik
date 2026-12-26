"""Schemas for paginated API responses."""

from __future__ import annotations

from collections.abc import Sequence  # noqa: TC003
from typing import TypedDict

import pydantic


class Paginated[T: pydantic.BaseModel](pydantic.BaseModel):
    """Generic pagination container for API responses with total count and data."""

    total: int
    data: Sequence[T]


class Page[T](TypedDict):
    """
    What the endpoint of a list returns: how many rows there are, and those of the page, before they are serialized.

    ``Paginated`` is the schema of the response, and this the type of what the endpoint makes it from::

        @router.get("/", response_model=Paginated[ProjectProfile])
        async def read_projects(q: ListQuery, context: UserContext) -> Page[Project]:
            total, data = await crud_projects.get_multi(context=context, **q)
            return {"total": total, "data": data}
    """

    total: int
    data: Sequence[T]
