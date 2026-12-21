"""
Tests that the request session runs its after-commit callbacks at the commit, before the response is sent.

Each test builds a plain FastAPI application that installs `_commit_session` app-wide with ``scope="function"``, as
kwik's application does, and binds the application's sessions to the test's rolled-back session.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import event, func, select

from kwik._next.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik._next.dependencies.session import _commit_session
from kwik._next.testing.client import KwikClient
from kwik._next.testing.fixtures import bind_app_sessions
from kwik.database import after_commit
from kwik.models import Role

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session as OrmSession
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from kwik.database import KwikAsyncSession
    from kwik.models import User

PROBE_PATH = "/probe"
PROBE_ROLE = "kwik-test-after-commit"
COMMITTED = "commit"
CALLBACK = "callback"
MANUAL_COMMIT_RETURNED = "manual commit returned"
RESPONSE_START = "response.start"
REFUSED = HTTPStatus.CONFLICT


def recording(app: ASGIApp, events: list[str]) -> ASGIApp:
    """Wrap an ASGI app, appending `RESPONSE_START` to `events` when the status line goes out."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        async def recording_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                events.append(RESPONSE_START)
            await send(message)

        await app(scope, receive, recording_send)

    return wrapped


def committing_app() -> FastAPI:
    """Return an application that commits every request's session before the response, as kwik's does."""
    return FastAPI(dependencies=[Depends(_commit_session, scope="function")])


def record_commits(session: AsyncSession, events: list[str]) -> None:
    """Append `COMMITTED` to `events` each time a transaction of `session` commits in the database."""

    def on_commit(_: OrmSession) -> None:
        events.append(COMMITTED)

    event.listen(session.sync_session, "after_commit", on_commit)


def before_response(events: list[str]) -> list[str]:
    """
    Return the events recorded before the status line went out.

    The request-scoped ``_get_session`` commits once more when it closes, after the response; that commit is not
    part of what the client can rely on, so the tests compare only what came before the response.
    """
    return events[: events.index(RESPONSE_START)]


async def count_roles(session: AsyncSession, name: str) -> int:
    """Return how many roles named `name` the session sees."""
    return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0


async def test_callback_runs_after_the_commit_and_before_the_response(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """A callback the endpoint registers runs after the request session commits, before the status line goes out."""
    events: list[str] = []
    app = committing_app()

    async def callback() -> None:
        events.append(CALLBACK)

    @app.post(PROBE_PATH)
    async def probe(app_session: Session) -> dict[str, bool]:
        record_commits(app_session, events)
        app_session.add(Role(name=PROBE_ROLE, is_active=True, creator_user_id=admin_user.id))
        after_commit(app_session, callback)
        return {"ok": True}

    async with bind_app_sessions(app, session), KwikClient(recording(app, events)) as client:
        response = await client.post(PROBE_PATH)

    assert response.status_code == HTTPStatus.OK
    assert before_response(events) == [COMMITTED, CALLBACK]
    assert events.count(CALLBACK) == 1
    assert await count_roles(session, PROBE_ROLE) == 1


async def test_callback_does_not_run_when_the_endpoint_raises(session: KwikAsyncSession, admin_user: User) -> None:
    """When the endpoint raises, nothing is committed and the callback it registered never runs."""
    events: list[str] = []
    app = committing_app()

    async def callback() -> None:
        events.append(CALLBACK)

    @app.post(PROBE_PATH)
    async def probe(app_session: Session) -> dict[str, bool]:
        record_commits(app_session, events)
        app_session.add(Role(name=PROBE_ROLE, is_active=True, creator_user_id=admin_user.id))
        await app_session.flush()
        after_commit(app_session, callback)
        raise HTTPException(status_code=REFUSED, detail="refused")

    async with bind_app_sessions(app, session), KwikClient(recording(app, events)) as client:
        response = await client.post(PROBE_PATH)

    assert response.status_code == REFUSED
    assert events == [RESPONSE_START]
    assert await count_roles(session, PROBE_ROLE) == 0


async def test_callback_runs_at_a_manual_commit_inside_the_endpoint(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """A callback runs at the endpoint's own ``await session.commit()``, not later at the request's commit."""
    events: list[str] = []
    app = committing_app()

    async def callback() -> None:
        events.append(CALLBACK)

    @app.post(PROBE_PATH)
    async def probe(app_session: Session) -> dict[str, bool]:
        record_commits(app_session, events)
        app_session.add(Role(name=PROBE_ROLE, is_active=True, creator_user_id=admin_user.id))
        after_commit(app_session, callback)
        await app_session.commit()
        events.append(MANUAL_COMMIT_RETURNED)
        return {"ok": True}

    async with bind_app_sessions(app, session), KwikClient(recording(app, events)) as client:
        response = await client.post(PROBE_PATH)

    assert response.status_code == HTTPStatus.OK
    assert before_response(events) == [COMMITTED, CALLBACK, MANUAL_COMMIT_RETURNED, COMMITTED]
    assert events.count(CALLBACK) == 1
    assert await count_roles(session, PROBE_ROLE) == 1
