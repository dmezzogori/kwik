"""`bounded_pagination` gives one route a bound of its own, which its OpenAPI document shows."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import Depends, FastAPI

from kwik.dependencies import Pagination, PaginationParameters, bounded_pagination
from kwik.testing import KwikClient

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

SMALL = 20
LARGE = 5000
OWN_DEFAULT = 10
USUAL_DEFAULT = 100


def _app(settings: BaseKwikSettings, max_limit: int, default_limit: int | None = None) -> FastAPI:
    """Return an application with a list route of its own bound and one with that of the settings."""
    app = FastAPI()
    app.state.settings = settings
    bounded = bounded_pagination(max_limit=max_limit, default_limit=default_limit)

    @app.get("/own")
    async def own(pagination: PaginationParameters = Depends(bounded)) -> PaginationParameters:  # noqa: B008, FAST002
        return pagination

    @app.get("/usual")
    async def usual(pagination: Pagination) -> PaginationParameters:
        return pagination

    return app


@pytest.mark.parametrize("max_limit", [SMALL, LARGE])
async def test_a_route_has_its_own_bound(settings: BaseKwikSettings, max_limit: int) -> None:
    """It counts in place of the setting, whether it is lower or higher, and only for this route."""
    assert SMALL < settings.PAGINATION_MAX_LIMIT < LARGE
    client = KwikClient(_app(settings, max_limit))

    at_bound = await client.get("/own", params={"skip": SMALL, "limit": max_limit})
    above = await client.get("/own", params={"limit": max_limit + 1})
    usual = await client.get("/usual", params={"limit": LARGE})

    assert at_bound.json() == {"skip": SMALL, "limit": max_limit}
    assert above.status_code == usual.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    await client.aclose()


def test_the_document_shows_the_bound(settings: BaseKwikSettings) -> None:
    """A client that is generated from it knows how much it may ask for."""
    (limit,) = [
        parameter
        for parameter in _app(settings, SMALL).openapi()["paths"]["/own"]["get"]["parameters"]
        if parameter["name"] == "limit"
    ]

    assert (limit["schema"]["maximum"], limit["schema"]["default"]) == (SMALL, SMALL)


@pytest.mark.parametrize(
    ("max_limit", "default_limit", "expected"),
    [(LARGE, None, USUAL_DEFAULT), (SMALL, None, SMALL), (SMALL, OWN_DEFAULT, OWN_DEFAULT)],
)
async def test_the_limit_without_one_in_the_request(
    settings: BaseKwikSettings, max_limit: int, default_limit: int | None, expected: int
) -> None:
    """It is 100, or the bound when that is lower, unless the route says otherwise."""
    client = KwikClient(_app(settings, max_limit, default_limit))

    assert (await client.get("/own")).json() == {"skip": 0, "limit": expected}
    await client.aclose()


@pytest.mark.parametrize(("max_limit", "default_limit"), [(0, None), (SMALL, SMALL + 1), (SMALL, -1)])
def test_a_bound_that_makes_no_sense_is_refused(max_limit: int, default_limit: int | None) -> None:
    """The mistake shows where the dependency is made."""
    with pytest.raises(ValueError, match="limit"):
        bounded_pagination(max_limit=max_limit, default_limit=default_limit)
