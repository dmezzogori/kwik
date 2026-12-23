"""A request that gets no database connection in time answers 503, and the log says so in one line."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, FastAPI
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.testclient import TestClient, WebSocketDenialResponse

from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import pool_timeout_handler
from kwik.testing.client import KwikClient
from tests.support import running

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 0.1}
POOL_MESSAGE = "QueuePool limit of size 1 overflow 0 reached"

router = APIRouter()


@router.get("/number")
async def read_number(session: Session) -> int:
    """Send one statement."""
    return await session.scalar(text("SELECT 1"))


async def test_a_starved_request_answers_503(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The client is told when to come back, and the next request finds the connection that came back."""
    app = Kwik(settings=settings.model_copy(update=ONE_CONNECTION), api_router=router).app
    path = f"{settings.API_V1_STR}/number"
    async with running(app), KwikClient(app) as client:
        loguru_messages.clear()
        async with app.state.SessionLocal() as holder:
            await holder.execute(text("SELECT 1"))
            starved = await client.get(path)
        served = await client.get(path)

    assert starved.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert int(starved.headers["Retry-After"]) > 0
    # What the pool looks like is for the log.
    assert starved.json() == {"detail": "The server is busy, try again later"}
    assert served.status_code == HTTPStatus.OK
    lines = [line for message in loguru_messages for line in message.splitlines() if "503" in line]
    assert len(lines) == 1
    assert f"GET {path}" in lines[0]
    assert POOL_MESSAGE in lines[0]
    assert "Traceback" not in "".join(loguru_messages)


def test_a_websocket_is_refused_the_same_way() -> None:
    """Before it is accepted, a socket can take an HTTP answer."""
    socket_app = FastAPI(exception_handlers={PoolTimeoutError: pool_timeout_handler})

    @socket_app.websocket("/socket")
    async def refuse() -> None:
        raise PoolTimeoutError(POOL_MESSAGE)

    with (
        TestClient(socket_app) as client,
        pytest.raises(WebSocketDenialResponse) as caught,
        client.websocket_connect("/socket"),
    ):
        pass

    assert caught.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE
