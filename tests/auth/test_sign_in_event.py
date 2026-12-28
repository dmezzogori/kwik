"""The event that an application gets, and what happens where nobody asks for it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import pytest
from fastapi import FastAPI, Request

from kwik.auth import SignInEvent, emit_sign_in_event
from kwik.auth.sign_in_events import _emit_after_commit
from kwik.database import KwikAsyncSession

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ADDRESS = "192.0.2.1"
USER_ID = 7
NOW = datetime(2026, 1, 1, tzinfo=UTC)
A_MOMENT = timedelta(seconds=30)
SECRET = "a-token-in-a-header"


def request_to(app: FastAPI, *, client: tuple[str, int] | None = (ADDRESS, 50000)) -> Request:
    """Return a request that no route of kwik handles."""
    headers = [(b"authorization", SECRET.encode())]
    return Request({"type": "http", "app": app, "headers": headers, "client": client})


def test_an_event_that_says_little() -> None:
    """What is not known is None, or empty."""
    event = SignInEvent(name="signed_in", at=NOW)

    assert dataclasses.asdict(event) == {
        "name": "signed_in",
        "at": NOW,
        "user_id": None,
        "by_user_id": None,
        "session_id": None,
        "ended_session_ids": (),
        "reason": None,
        "details": {},
        "request": None,
    }
    assert event.address is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.name = "another"  # type: ignore[misc]


@pytest.mark.parametrize(("client", "address"), [((ADDRESS, 50000), ADDRESS), (None, None)])
def test_the_address_is_that_of_the_client(client: tuple[str, int] | None, address: str | None) -> None:
    """The address is there when the server knows it, and the text of an event has nothing of the request."""
    event = SignInEvent(name="signed_in", at=NOW, request=request_to(FastAPI(), client=client))

    assert event.address == address
    assert "request" not in repr(event)
    assert SECRET not in repr(event)


async def test_the_function_gets_the_event() -> None:
    """Outside a route it is called at once, with what was given and a session of its own that nobody has used."""
    given: list[tuple[SignInEvent, KwikAsyncSession]] = []

    async def on_event(event: SignInEvent, session: KwikAsyncSession) -> None:
        given.append((event, session))

    app = FastAPI()
    app.state.on_sign_in_event = on_event
    app.state.SessionLocal = KwikAsyncSession
    details = {"device": "phone"}
    request = request_to(app)

    await emit_sign_in_event(
        request,
        "second_factor_added",
        user_id=USER_ID,
        by_user_id=USER_ID + 1,
        session_id="s-1",
        ended_session_ids=["s-2"],
        reason="own",
        details=details,
    )
    details["device"] = "changed later"

    ((event, session),) = given
    assert event == SignInEvent(
        name="second_factor_added",
        at=event.at,
        user_id=USER_ID,
        by_user_id=USER_ID + 1,
        session_id="s-1",
        ended_session_ids=("s-2",),
        reason="own",
        details={"device": "phone"},
        request=request,
    )
    assert event.at.tzinfo is UTC
    assert datetime.now(UTC) - event.at < A_MOMENT
    # So that it goes into a JSON column.
    assert json.dumps(event.details) == '{"device": "phone"}'
    assert isinstance(session, KwikAsyncSession)


@pytest.mark.parametrize("with_state", [False, True])
async def test_without_a_function_nothing_happens(*, with_state: bool) -> None:
    """Nor without a request, so that code can emit an event wherever it runs. No session is made."""
    app = FastAPI()
    if with_state:
        app.state.on_sign_in_event = None

    await emit_sign_in_event(request_to(app), "signed_in")
    await emit_sign_in_event(None, "signed_in")
    # It does not look at the session, which would have to be one of kwik.
    _emit_after_commit(None, request_to(app), "signed_in")  # type: ignore[arg-type]
    _emit_after_commit(None, None, "signed_in")  # type: ignore[arg-type]


def app_with(function: Callable[[SignInEvent, KwikAsyncSession], Awaitable[None]]) -> FastAPI:
    """Return an application with a function, and sessions that nobody uses."""
    app = FastAPI()
    app.state.on_sign_in_event = function
    app.state.SessionLocal = KwikAsyncSession
    return app


async def test_a_caller_that_is_cancelled() -> None:
    """A cancel scope, as that of a middleware when the client leaves, waits until the function has the event."""
    given: list[str] = []

    async def on_event(event: SignInEvent, _: KwikAsyncSession) -> None:
        scope.cancel()
        await anyio.lowlevel.checkpoint()
        given.append(event.name)

    with anyio.CancelScope() as scope:
        await emit_sign_in_event(request_to(app_with(on_event)), "signed_in")
        await anyio.lowlevel.checkpoint()
        given.append("the caller goes on")

    assert given == ["signed_in"]


async def test_a_function_that_is_cancelled() -> None:
    """A task that is cancelled ends: only an error of the function goes into the log."""

    async def on_event(*_: object) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await emit_sign_in_event(request_to(app_with(on_event)), "signed_in")


async def test_the_time_is_that_of_the_call() -> None:
    """The commit may come much later."""
    given: list[datetime] = []

    async def on_event(event: SignInEvent, _: KwikAsyncSession) -> None:
        given.append(event.at)

    async with KwikAsyncSession() as session:
        _emit_after_commit(session, request_to(app_with(on_event)), "signed_in")
        called = datetime.now(UTC)
        await anyio.sleep(0.01)
        await session.commit()

    (at,) = given
    assert at <= called
