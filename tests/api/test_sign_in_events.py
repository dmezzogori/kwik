"""
The function of an application that gets the sign-in events: when it is called, and what kwik's routes tell it.

The application of these tests has one database connection. A request that held it while the function runs would leave
none for the function, whose event would then be missing.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated

import pytest
from fastapi import APIRouter, BackgroundTasks, Depends, Request, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy import JSON, DateTime, String, func, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import SignInEvent, emit_sign_in_event
from kwik.auth.sign_in_events import _emit_after_commit
from kwik.database import after_commit
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.exceptions import AccessDeniedError
from kwik.exceptions.auth import SessionRevokedError
from kwik.testing.client import KwikClient
from tests.shared import marker_name
from tests.support import converse

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.types import Message, Receive, Scope, Send

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

API = "/api/v1"
OWN = f"{API}/own"
# With a short wait for a connection, so that a test in which somebody else has it fails soon.
ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 0.2}
# As in production, where no error has the values of a row.
SETTINGS = {**ONE_CONNECTION, "POSTGRES_HIDE_PARAMETERS": True}
A_MOMENT = timedelta(seconds=30)

type OnEvent = Callable[[SignInEvent, KwikAsyncSession], Awaitable[None]]


class RecordBase(DeclarativeBase):
    """The base of the table below, which only the databases of these tests have."""


class SignInRecord(RecordBase):
    """The table of an application, as the handbook has it."""

    __tablename__ = "kwik_test_sign_in_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    name: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int | None]
    address: Mapped[str | None] = mapped_column(String(45))
    details: Mapped[dict] = mapped_column(JSON)


class Note(RecordBase):
    """What a request writes."""

    __tablename__ = "kwik_test_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)


class MissingRecord(RecordBase):
    """A table that was never made."""

    __tablename__ = "kwik_test_missing_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


async def record(event: SignInEvent, session: AsyncSession) -> None:
    """Add a row, as the handbook does."""
    session.add(
        SignInRecord(at=event.at, name=event.name, user_id=event.user_id, address=event.address, details=event.details)
    )


own_router = APIRouter(prefix="/own")


@own_router.post("/refuse")
async def refuse(request: Request, session: Session, name: str = "") -> None:
    """Write, emit two events and refuse the request."""
    session.add(Note(name=name or marker_name()))
    await session.flush()
    await emit_sign_in_event(request, "first", user_id=1, details={"device": "phone"})
    await emit_sign_in_event(request, "second")
    raise AccessDeniedError


@own_router.post("/catch")
async def catch(request: Request, session: Session, name: str) -> str:
    """Go on after a refusal, with an object of the session."""
    note = Note(name=name)
    session.add(note)
    await session.flush()
    with suppress(AccessDeniedError):
        await refuse(request, session)
    return note.name


@own_router.post("/commit")
async def commit(request: Request, session: Session, name: str) -> None:
    """Write, and emit events that count only when that is committed, and one that always does."""
    _emit_after_commit(session, request, "committed", user_id=1)
    after_commit(session, emit_sign_in_event, request, "committed too")
    await emit_sign_in_event(request, "always")
    # A second note with a name is refused at the commit.
    session.add(Note(name=name))


@own_router.post("/revoke")
async def revoke(request: Request, session: Session, name: str) -> None:
    """Raise the one error with which kwik commits."""
    session.add(Note(name=name))
    _emit_after_commit(session, request, "committed")
    raise SessionRevokedError


@own_router.post("/later")
async def later(request: Request, tasks: BackgroundTasks) -> None:
    """Emit an event after the answer."""
    tasks.add_task(emit_sign_in_event, request, "later")


@own_router.websocket("/socket")
async def socket(websocket: WebSocket, session: Session) -> None:
    """Use the session and end its transaction, emit an event, and say how many there are now."""
    await websocket.accept()
    await session.execute(text("SELECT 1"))
    await session.commit()
    await emit_sign_in_event(websocket, "in a socket", user_id=1)
    await websocket.send_text(str(await session.scalar(select(func.count()).select_from(SignInRecord))))


async def noting(request: Request, session: Session) -> AsyncGenerator[Note, None]:
    """Give a note, and emit an event with its name when the route fails, as a dependency may that keeps a log."""
    note = (await session.scalars(select(Note))).one()
    try:
        yield note
    except AccessDeniedError:
        await emit_sign_in_event(request, "in a dependency", details={"name": note.name})
        raise


@own_router.post("/noted")
async def noted(request: Request, note: Annotated[Note, Depends(noting)]) -> None:
    """Refuse the request."""
    await emit_sign_in_event(request, "in the route", details={"name": note.name})
    raise AccessDeniedError


class HandledError(Exception):
    """An error for which the application has a handler."""


@own_router.post("/handled")
async def handled() -> None:
    """Raise it."""
    raise HandledError


async def handle(request: Request, _: Exception) -> JSONResponse:
    """Emit an event for the error, and answer."""
    await emit_sign_in_event(request, "handled")
    return JSONResponse({}, HTTPStatus.CONFLICT)


def application(settings: BaseKwikSettings) -> Kwik:
    """Return an application with the routes of kwik and those of this module."""
    router = build_api_router()
    router.include_router(own_router)
    kwik = Kwik(settings=settings.model_copy(update=SETTINGS), api_router=router)
    kwik.app.exception_handler(HandledError)(handle)
    return kwik


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application whose requests share one connection."""
    return application(settings)


@pytest.fixture
async def recorder(concurrent_client: KwikClient) -> KwikClient:
    """Return a client of the application, on a database with the table, whose events go into it."""
    state = concurrent_client.app.state
    async with state.SessionLocal.begin() as session:
        for model in (SignInRecord, Note):
            await (await session.connection()).run_sync(model.__table__.create)
    state.on_sign_in_event = record
    return concurrent_client


async def records(recorder: KwikClient) -> list[SignInRecord]:
    """Return the rows in their order."""
    async with recorder.app.state.SessionLocal() as session:
        return list(await session.scalars(select(SignInRecord).order_by(SignInRecord.id)))


async def names(recorder: KwikClient) -> list[str]:
    """Return the names of the events in their order."""
    return [row.name for row in await records(recorder)]


async def has_note(recorder: KwikClient, name: str) -> bool:
    """Return whether a note was committed."""
    async with recorder.app.state.SessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(Note).where(Note.name == name)) == 1


class TestWhenTheFunctionIsCalled:
    """When the route has ended, and its transaction with it."""

    async def test_a_refusal(self, recorder: KwikClient) -> None:
        """The request is rolled back, and its events stay, in their order."""
        name = marker_name()

        response = await recorder.post(f"{OWN}/refuse", params={"name": name})

        assert response.status_code == HTTPStatus.FORBIDDEN
        first, second = await records(recorder)
        assert (first.name, second.name) == ("first", "second")
        assert (first.user_id, first.address, first.details) == (1, "testclient", {"device": "phone"})
        assert datetime.now(UTC) - first.at < A_MOMENT
        assert not await has_note(recorder, name)

    async def test_a_refusal_that_is_caught(self, recorder: KwikClient) -> None:
        """A route that goes on after it finds its objects as they were, and what it has written is committed."""
        name = marker_name()

        response = await recorder.post(f"{OWN}/catch", params={"name": name})

        assert response.json() == name
        assert await names(recorder) == ["first", "second"]
        assert await has_note(recorder, name)

    async def test_a_dependency_that_sees_the_refusal(self, recorder: KwikClient) -> None:
        """It finds its objects as they were, as without the function, and its own event is sent with the others."""
        name = marker_name()
        async with recorder.app.state.SessionLocal.begin() as session:
            session.add(Note(name=name))
        assert (await recorder.post(f"{OWN}/noted")).status_code == HTTPStatus.FORBIDDEN
        first, second = await records(recorder)
        assert (first.name, second.name) == ("in the route", "in a dependency")
        assert first.details == second.details == {"name": name}

    async def test_what_counts_only_when_it_is_committed(self, recorder: KwikClient) -> None:
        """A commit that fails sends what always counts, and nothing else."""
        name = marker_name()

        assert (await recorder.post(f"{OWN}/commit", params={"name": name})).is_success
        assert await names(recorder) == ["always", "committed", "committed too"]

        again = await recorder.sibling(raise_server_exceptions=False).post(f"{OWN}/commit", params={"name": name})
        assert again.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert await names(recorder) == ["always", "committed", "committed too", "always"]

    async def test_a_revoked_session(self, recorder: KwikClient) -> None:
        """Its error commits, and the events that wait for the commit are sent."""
        name = marker_name()

        response = await recorder.post(f"{OWN}/revoke", params={"name": name})

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert await names(recorder) == ["committed"]
        assert await has_note(recorder, name)

    @pytest.mark.parametrize(
        ("path", "events"), [("refuse", ["first", "second"]), ("commit", ["always", "committed", "committed too"])]
    )
    async def test_before_the_answer(self, recorder: KwikClient, path: str, events: list[str]) -> None:
        """Whoever gets the answer finds the event."""
        order: list[str] = []

        async def note(event: SignInEvent, _: AsyncSession) -> None:
            order.append(event.name)

        async def noting_app(scope: Scope, receive: Receive, send: Send) -> None:
            async def noting_send(message: Message) -> None:
                order.append(message["type"])
                await send(message)

            await recorder.app(scope, receive, noting_send)

        recorder.app.state.on_sign_in_event = note
        async with KwikClient(noting_app) as noting_client:
            await noting_client.post(f"{OWN}/{path}", params={"name": marker_name()})

        assert order == [*events, "http.response.start", "http.response.body"]

    async def test_after_the_answer(self, recorder: KwikClient) -> None:
        """A task has no route around it any more, so its event is sent at once."""
        assert (await recorder.post(f"{OWN}/later")).is_success
        assert await names(recorder) == ["later"]

    async def test_in_the_handler_of_an_error(self, recorder: KwikClient) -> None:
        """It runs after the route too."""
        assert (await recorder.post(f"{OWN}/handled")).status_code == HTTPStatus.CONFLICT
        assert await names(recorder) == ["handled"]

    async def test_in_a_socket(self, recorder: KwikClient) -> None:
        """Its route may go on for hours, so its events are sent at once too."""
        sent = await converse(recorder.app, f"{OWN}/socket")

        assert [message["text"] for message in sent if message["type"] == "websocket.send"] == ["1"]

    async def test_a_mounted_application(self, recorder: KwikClient, settings: BaseKwikSettings) -> None:
        """It has a function of its own, or none, as it has its own limiter."""
        inner = application(settings).app
        inner.state.SessionLocal = recorder.app.state.SessionLocal
        inner.state.settings = settings
        given: list[str] = []

        async def note(event: SignInEvent, _: AsyncSession) -> None:
            given.append(event.name)

        outer = APIRouter()
        outer.mount("/inner", inner)
        async with KwikClient(outer) as outer_client:
            for function in (None, note):
                inner.state.on_sign_in_event = function
                response = await outer_client.post(f"/inner{OWN}/refuse")
                assert response.status_code == HTTPStatus.FORBIDDEN

        assert given == ["first", "second"]
        assert await names(recorder) == []


class TestAFunctionThatFails:
    """The answer is what it would be without the function, and the log says what is missing."""

    @staticmethod
    async def fail(event: SignInEvent, _: AsyncSession) -> None:
        """Fail at the first event."""
        if event.name in {"first", "always"}:
            msg = "no such thing"
            raise LookupError(msg)

    @staticmethod
    async def write_nowhere(event: SignInEvent, session: AsyncSession) -> None:
        """Write the first event into a table that is not there."""
        if event.name in {"first", "always"}:
            session.add(MissingRecord(name="a value of the row"))

    @pytest.mark.parametrize("function", [fail, write_nowhere])
    async def test_the_answer_stays(self, recorder: KwikClient, function: OnEvent, loguru_messages: list[str]) -> None:
        """One event is lost, the next is sent, and no value of a row is in the log."""

        async def fail_or_record(event: SignInEvent, session: KwikAsyncSession) -> None:
            await function(event, session)
            await record(event, session)

        recorder.app.state.on_sign_in_event = fail_or_record
        name = marker_name()

        refused = await recorder.post(f"{OWN}/refuse")
        committed = await recorder.post(f"{OWN}/commit", params={"name": name})

        assert (refused.status_code, committed.status_code) == (HTTPStatus.FORBIDDEN, HTTPStatus.OK)
        assert await names(recorder) == ["second", "committed", "committed too"]
        assert await has_note(recorder, name)
        lines = [line for line in loguru_messages if "on_sign_in_event" in line.splitlines()[0]]
        heads = [line.splitlines()[0] for line in lines]
        assert [head[head.index("on_sign_in_event") :] for head in heads] == [
            f"on_sign_in_event failed, and the event '{event}' is lost" for event in ("first", "always")
        ]
        assert all("Traceback" in line and "a value of the row" not in line for line in lines)


async def test_in_the_transaction_of_a_test(client: KwikClient, session: KwikAsyncSession) -> None:
    """With the `client` fixture the row of the function is on the connection of the test, as all others."""
    await (await session.connection()).run_sync(RecordBase.metadata.create_all)
    client.app.state.on_sign_in_event = record

    assert (await client.post(f"{OWN}/refuse")).status_code == HTTPStatus.FORBIDDEN
    assert (await client.post(f"{OWN}/commit", params={"name": marker_name()})).is_success

    events = list(await session.scalars(select(SignInRecord.name).order_by(SignInRecord.id)))
    assert events == ["first", "second", "always", "committed", "committed too"]


async def test_a_function_that_writes_nothing_needs_no_connection(recorder: KwikClient) -> None:
    """One that hands the event on to somewhere else works while others have all connections."""
    given: list[str] = []

    async def note(event: SignInEvent, _: AsyncSession) -> None:
        given.append(event.name)

    recorder.app.state.on_sign_in_event = note
    async with recorder.app.state.SessionLocal() as other:
        await other.execute(text("SELECT 1"))
        assert (await recorder.post(f"{OWN}/later")).is_success

    assert given == ["later"]


async def test_the_function_can_write_to_what_the_request_has_locked(recorder: KwikClient) -> None:
    """The lock is gone when it runs, so nobody waits for anybody."""

    async def rename(_: SignInEvent, session: AsyncSession) -> None:
        for note in await session.scalars(select(Note)):
            note.name = f"{note.name}-seen"

    name = marker_name()
    recorder.app.state.on_sign_in_event = rename

    assert (await recorder.post(f"{OWN}/revoke", params={"name": name})).status_code == HTTPStatus.UNAUTHORIZED

    assert await has_note(recorder, f"{name}-seen")


class TestTheArgument:
    """What `Kwik` takes."""

    def test_it_is_on_the_state(self, settings: BaseKwikSettings) -> None:
        """It is readable before the start, and None without one."""
        app = Kwik(settings=settings, api_router=APIRouter(), on_sign_in_event=record).app
        assert app.state.on_sign_in_event is record
        assert Kwik(settings=settings, api_router=APIRouter()).app.state.on_sign_in_event is None

    def test_it_is_a_coroutine_function(self, settings: BaseKwikSettings) -> None:
        """Another one would write nothing, and nobody would know."""
        with pytest.raises(TypeError, match=r"^on_sign_in_event must be a coroutine function \(async def\), and "):
            Kwik(settings=settings, api_router=APIRouter(), on_sign_in_event=print)  # type: ignore[arg-type]
