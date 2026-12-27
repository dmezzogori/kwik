"""The header that lets nginx pass a stream on at once, and who compresses the responses."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import async_sessionmaker

from kwik.applications import Kwik
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable

HINT = "X-Accel-Buffering"
# Longer than what is too short to be worth compressing.
LONG = ["a line of a long answer"] * 100

router = APIRouter()


async def lines() -> AsyncGenerator[str, None]:
    """Give a short body in two parts."""
    yield "1\n"
    yield "2\n"


@router.get("/stream")
async def stream(media_type: str, hint: str | None = None) -> StreamingResponse:
    """Send a stream of a type, with a header of its own."""
    return StreamingResponse(lines(), media_type=media_type, headers=None if hint is None else {HINT: hint})


@router.get("/json-lines")
async def json_lines() -> AsyncIterable[int]:
    """Send JSON lines as FastAPI does it."""
    yield 1
    yield 2


@router.get("/json")
async def long_json() -> JSONResponse:
    """Send a long answer."""
    return JSONResponse(LONG)


async def get(settings: BaseKwikSettings, path: str, **changes: object) -> httpx2.Response:
    """Send a request to an application with these settings, which needs no database."""
    settings = BaseKwikSettings.model_validate(settings.model_dump() | changes)
    app = Kwik(settings=settings, api_router=router).app
    app.state.SessionLocal = async_sessionmaker()
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://app/api/v1") as client:
        return await client.get(path, headers={"Accept-Encoding": "gzip"})


@pytest.mark.parametrize(
    "media_type",
    [
        "text/event-stream",
        "application/jsonl",
        "application/x-ndjson",
        "application/jsonl; charset=utf-8",
        "Application/JSONL",
    ],
)
async def test_what_has_to_arrive_at_once_has_the_hint(settings: BaseKwikSettings, media_type: str) -> None:
    """Without it nginx keeps the lines until it has enough of them."""
    response = await get(settings, f"/stream?media_type={media_type}")
    assert response.headers.get_list(HINT) == ["no"]
    assert response.text == "1\n2\n"


async def test_the_json_lines_of_fastapi_have_it_too(settings: BaseKwikSettings) -> None:
    """FastAPI sends it for its event streams alone."""
    assert (await get(settings, "/json-lines")).headers.get_list(HINT) == ["no"]


@pytest.mark.parametrize("path", ["/stream?media_type=text/csv", "/stream?media_type=text/plain", "/json", "/nowhere"])
async def test_everything_else_has_none(settings: BaseKwikSettings, path: str) -> None:
    """An export is done sooner when nginx takes it as fast as it comes, and frees the connection to the database."""
    assert HINT not in (await get(settings, path)).headers


async def test_the_header_of_a_route_stays(settings: BaseKwikSettings) -> None:
    """The route knows better."""
    response = await get(settings, "/stream?media_type=application/jsonl&hint=yes")
    assert response.headers.get_list(HINT) == ["yes"]


@pytest.mark.parametrize(
    ("changes", "encoding"),
    [({}, "gzip"), ({"RESPONSE_COMPRESSION": True}, "gzip"), ({"RESPONSE_COMPRESSION": False}, None)],
)
async def test_the_compression_can_be_left_to_a_proxy(
    settings: BaseKwikSettings, changes: dict[str, object], encoding: str | None
) -> None:
    """Kwik compresses in Python, which costs the worker time."""
    response = await get(settings, "/json", **changes)
    assert response.headers.get("Content-Encoding") == encoding
    assert response.json() == LONG
