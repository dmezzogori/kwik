"""Search query dependency for FastAPI endpoints."""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import Depends, Query

_MAX_SEARCH_LENGTH: Final[int] = 100


async def _read_search(search: Annotated[str | None, Query(max_length=_MAX_SEARCH_LENGTH)] = None) -> str | None:
    """
    Search query parameter parser, to be used as endpoint dependency beside `ListQuery`.

    The text comes without the spaces around it, and as None when nothing is left. `AutoCRUD.paginate` and
    `AutoCRUD.filtered` take it as ``search``.
    """
    return (search or "").strip() or None


Search = Annotated[str | None, Depends(_read_search)]

__all__ = ["Search"]
