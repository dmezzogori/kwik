"""A route with `Search`, beside `ListQuery`, reads the text of a search from the query string."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar

import pytest
from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from kwik.applications import Kwik
from kwik.crud import AutoCRUD, NoUserCtx
from kwik.dependencies import Filters, ListQuery, NoUserContext, Search  # noqa: TC001 - FastAPI reads the annotations
from kwik.schemas import Page, Paginated
from kwik.testing.fixtures.app_client import bound_client
from tests.crud.models_for_tests import Parent

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from kwik.database import KwikAsyncSession
    from kwik.dependencies import ParsedSortingQuery
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.app_client import LifespanRegistry

NAMES = ["Anna", "Hannah", "Otto"]
LONGEST = 100


class Named(BaseModel):
    """The name of a parent."""

    name: str


class ParentCRUD(AutoCRUD[NoUserCtx, Parent, Named, Named, int]):
    """CRUD for parents, without a search."""

    list_allowed_fields: ClassVar[set[str]] = {"name"}


class SearchedParentCRUD(ParentCRUD):
    """CRUD for parents with a search."""

    list_search_fields: ClassVar[Sequence[str]] = ("name",)


class EarlierParentCRUD(SearchedParentCRUD):
    """CRUD for parents as an application may have it since before there was a search, with a rule for its lists."""

    async def get_multi(
        self,
        *,
        skip: int = 0,
        limit: int = 100,
        sort: ParsedSortingQuery | None = None,
        context: NoUserCtx,
        **filters: str | float | bool,
    ) -> tuple[int, list[Parent]]:
        """List the parents backwards, unless somebody asks for another order."""
        backwards = sort or [("name", "desc")]
        return await super().get_multi(skip=skip, limit=limit, sort=backwards, context=context, **filters)


router = APIRouter()


@router.get("/searched", response_model=Paginated[Named])
async def read_searched(q: ListQuery, search: Search, context: NoUserContext) -> Page[Parent]:
    """List the parents that match."""
    total, data = await SearchedParentCRUD().paginate(select(Parent), search=search, context=context, **q)
    return {"total": total, "data": data}


@router.get("/unsearched", response_model=Paginated[Named])
async def read_unsearched(q: ListQuery, search: Search, context: NoUserContext) -> Page[Parent]:
    """List the parents with a class that says nothing about a search."""
    total, data = await ParentCRUD().paginate(select(Parent), search=search, context=context, **q)
    return {"total": total, "data": data}


@router.get("/earlier", response_model=Paginated[Named])
async def read_earlier(q: ListQuery, context: NoUserContext) -> Page[Parent]:
    """List the parents as before there was a search."""
    total, data = await EarlierParentCRUD().get_multi(context=context, **q)
    return {"total": total, "data": data}


@router.get("/every-name")
async def read_every_name(filters: Filters, search: Search, context: NoUserContext) -> list[str]:
    """Return the names of all that match, without a page, as the handbook does it with the ids."""
    matching = SearchedParentCRUD().filtered(select(Parent.name).order_by(Parent.id), search=search, **filters)
    return list(await context.session.scalars(matching))


@router.get("/text")
async def read_text(search: Search) -> str | None:
    """Return what the dependency gives."""
    return search


@pytest.fixture(scope="module")
def listing_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with the routes above."""
    return Kwik(settings=settings.model_copy(update={"API_V1_STR": ""}), api_router=router)


@pytest.fixture
async def listing_client(
    listing_app: Kwik,
    session: KwikAsyncSession,
    _kwik_lifespans: LifespanRegistry,
    kwik_allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """Return a client of the application, with parents in the database."""
    session.add_all(Parent(name=name) for name in NAMES)
    await session.flush()
    async with bound_client(
        listing_app.app, session, lifespans=_kwik_lifespans, allowed_thread_prefixes=kwik_allowed_thread_prefixes
    ) as client:
        yield client


async def _names(client: KwikClient, path: str, params: dict[str, str | int]) -> tuple[int, list[str]]:
    """Return the total of a list, and the names of its page."""
    response = await client.get(path, params=params)
    assert response.status_code == HTTPStatus.OK, response.text
    found = response.json()
    return found["total"], [parent["name"] for parent in found["data"]]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, (3, NAMES)),
        ({"search": "ANNA"}, (2, ["Anna", "Hannah"])),
        ({"search": " anna ", "sorting": "name:desc", "limit": 1}, (2, ["Hannah"])),
        ({"search": "anna", "filter_key": "name", "value": "Anna"}, (1, ["Anna"])),
        ({"search": "%"}, (0, [])),
        ({"search": "  "}, (3, NAMES)),
        ({"search": ""}, (3, NAMES)),
    ],
)
async def test_a_route_with_a_search(
    listing_client: KwikClient, params: dict[str, str | int], expected: tuple[int, list[str]]
) -> None:
    """It goes with the sorting, the filter and the page of the same request."""
    assert await _names(listing_client, "/searched", params) == expected


@pytest.mark.parametrize(("sent", "given"), [(None, None), ("", None), (" \t", None), (" a b ", "a b")])
async def test_what_the_dependency_gives(listing_client: KwikClient, sent: str | None, given: str | None) -> None:
    """The text without the spaces around it, or None when nothing is left."""
    response = await listing_client.get("/text", params={} if sent is None else {"search": sent})

    assert response.json() == given


async def test_a_long_search_is_refused(listing_client: KwikClient) -> None:
    """The OpenAPI document has the bound."""
    at_bound = await listing_client.get("/searched", params={"search": "a" * LONGEST})
    above = await listing_client.get("/searched", params={"search": "a" * (LONGEST + 1)})

    assert (at_bound.status_code, above.status_code) == (HTTPStatus.OK, HTTPStatus.UNPROCESSABLE_ENTITY)


def test_the_document_shows_the_bound(listing_app: Kwik) -> None:
    """A client that is generated from it knows how much it may send."""
    (search,) = [
        parameter
        for parameter in listing_app.app.openapi()["paths"]["/searched"]["get"]["parameters"]
        if parameter["name"] == "search"
    ]

    assert search["required"] is False
    assert {"type": "string", "maxLength": LONGEST} in search["schema"]["anyOf"]


@pytest.mark.parametrize(
    ("path", "params", "detail"),
    [
        ("/searched", {"search": "a\0"}, "Invalid search"),
        ("/searched", {"filter_key": "search", "value": "a"}, "Invalid filter field 'search'"),
        ("/searched", {"filter_key": "self", "value": "a"}, "Invalid filter field 'self'"),
        ("/every-name", {"filter_key": "search", "value": "a"}, "Invalid filter field 'search'"),
        ("/every-name", {"filter_key": "limit", "value": "1"}, "Invalid filter field 'limit'"),
        ("/unsearched", {"search": "a"}, "This list has no search"),
    ],
)
async def test_a_search_that_cannot_be_done_is_refused(
    listing_client: KwikClient, path: str, params: dict[str, str], detail: str
) -> None:
    """With a 400 that says why."""
    response = await listing_client.get(path, params=params)

    assert (response.status_code, response.json()) == (HTTPStatus.BAD_REQUEST, {"detail": detail})


async def test_every_match_without_a_page(listing_client: KwikClient) -> None:
    """The filter and the search of the same request."""
    found = await listing_client.get("/every-name", params={"search": "ANNA"})
    filtered = await listing_client.get("/every-name", params={"search": "a", "filter_key": "name", "value": "Anna"})

    assert found.json() == ["Anna", "Hannah"]
    assert filtered.json() == ["Anna"]


async def test_a_class_that_overrides_get_multi_as_before(listing_client: KwikClient) -> None:
    """It knows nothing of a search, and its rule holds."""
    assert await _names(listing_client, "/earlier", {}) == (3, NAMES[::-1])
    assert await _names(listing_client, "/earlier", {"filter_key": "name", "value": "Otto"}) == (1, ["Otto"])
