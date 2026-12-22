"""
What a task of the application's lifespan does with the database while tests run.

Such a task goes on during every test, at moments that no test chooses. It keeps the session factory that the
application made for itself, on the worker's database, with both clients.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
import pytest
from sqlalchemy import delete

from kwik._next.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, rolled_back_session
from kwik._next.testing.fixtures.app_client import LifespanRegistry, bound_client
from kwik._next.testing.fixtures.concurrent import client_on_a_clone
from kwik.models import Role
from tests._next.testing.role_app import ROLES_PATH, count_roles, count_roles_outside, role_application
from tests.shared import marker_name

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from fastapi import FastAPI
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik._next.applications import Kwik
    from kwik._next.testing.client import KwikClient
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

    type Job = Callable[[FastAPI], Awaitable[None]]
    type ClientWithJob = Callable[[Job], AbstractAsyncContextManager[KwikClient]]

OLD = "kwik-test-lifespan-old"
NEW = "kwik-test-lifespan-new"
ONE_ROLE = 1
NO_ROLE = 0
POLL_SECONDS = 0.002
ROUNDS = 20
LIMIT_SECONDS = 30


def application_with_job(settings: BaseKwikSettings, job: Job) -> Kwik:
    """Return an application whose lifespan runs `job` in a task, until the shutdown."""
    kwik = role_application(settings)
    own_lifespan = kwik.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        async with own_lifespan(app), anyio.create_task_group() as group:
            group.start_soon(job, app)
            yield
            group.cancel_scope.cancel()

    kwik.app.router.lifespan_context = lifespan
    return kwik


@pytest.fixture
async def lifespans(
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> AsyncGenerator[LifespanRegistry, None]:
    """Return an empty registry, stopped after the test, which raises what made a job fail."""
    registry = LifespanRegistry()
    yield registry
    await registry.stop_all()


@pytest.fixture(params=["client", "concurrent_client"])
def client_with_job(  # noqa: PLR0913, PLR0917 - fixtures
    request: pytest.FixtureRequest,
    settings: BaseKwikSettings,
    engine: AsyncEngine,
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],
    lifespans: LifespanRegistry,
    admin_user: User,  # noqa: ARG001 - the baseline
) -> ClientWithJob:
    """Return a function that makes the client of the fixture, of an application whose lifespan runs a job."""

    @asynccontextmanager
    async def make(job: Job) -> AsyncGenerator[KwikClient, None]:
        kwik = application_with_job(settings, job)
        shared = {"lifespans": lifespans, "allowed_thread_prefixes": DEFAULT_ALLOWED_THREAD_PREFIXES}
        if request.param == "client":
            async with (
                rolled_back_session(engine) as session,
                bound_client(kwik.app, session, **shared) as client,
            ):
                yield client
        else:
            async with client_on_a_clone(kwik, settings=settings, engines=engine_registry, **shared) as client:
                yield client

    return make


async def create_role(client: KwikClient, user: User) -> str:
    """Create a role named `OLD` with a request, and return its path."""
    response = await client.post(ROLES_PATH, params={"name": OLD, "creator_id": user.id})
    return f"{ROLES_PATH}/{response.json()['id']}"


async def test_a_task_that_only_reads_discards_nothing(client_with_job: ClientWithJob, admin_user: User) -> None:
    """Its session is open while a request commits, and is closed after that."""
    wanted, is_open, close, is_closed = (asyncio.Event() for _ in range(4))
    databases: list[str | None] = []

    async def read(app: FastAPI) -> None:
        databases.append(app.state.SessionLocal().bind.url.database)
        await wanted.wait()
        async with app.state.SessionLocal() as session:
            await count_roles(session, OLD)
            databases.append(session.bind.engine.url.database)
            is_open.set()
            await close.wait()
        is_closed.set()

    async with client_with_job(read) as client, asyncio.timeout(LIMIT_SECONDS):
        path = await create_role(client, admin_user)
        wanted.set()
        await is_open.wait()
        assert (await client.put(path, params={"name": NEW})).status_code == HTTPStatus.OK
        close.set()
        await is_closed.wait()

        assert (await client.get(ROLES_PATH, params={"name": NEW})).json() == {"count": ONE_ROLE}

    at_the_start, during_the_test = databases
    assert during_the_test == at_the_start


async def test_what_a_task_commits_is_committed_for_real(
    client_with_job: ClientWithJob, admin_user: User, engine: AsyncEngine
) -> None:
    """The task has a connection of its own, on the worker's database, and leaves the transaction of the test alone."""
    name = marker_name()
    wanted, has_written = asyncio.Event(), asyncio.Event()

    async def write(app: FastAPI) -> None:
        await wanted.wait()
        async with app.state.SessionLocal.begin() as session:
            session.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))
        has_written.set()

    try:
        async with client_with_job(write) as client, asyncio.timeout(LIMIT_SECONDS):
            await create_role(client, admin_user)
            wanted.set()
            await has_written.wait()
            assert (await client.get(ROLES_PATH, params={"name": OLD})).json() == {"count": ONE_ROLE}
            assert await count_roles_outside(engine, name) == ONE_ROLE

        assert await count_roles_outside(engine, name) == ONE_ROLE
        assert await count_roles_outside(engine, OLD) == NO_ROLE
    finally:
        async with engine.begin() as connection:
            await connection.execute(delete(Role).where(Role.name == name))


async def test_a_task_that_polls_disturbs_no_request(client_with_job: ClientWithJob, admin_user: User) -> None:
    """However often it opens a session, also while the database is cloned, requests keep what they committed."""
    polls: list[int] = []

    async def poll(app: FastAPI) -> None:
        while True:
            async with app.state.SessionLocal() as session:
                polls.append(await count_roles(session, OLD))
            await asyncio.sleep(POLL_SECONDS)

    async with client_with_job(poll) as client:
        path = await create_role(client, admin_user)
        before = len(polls)
        for number in range(ROUNDS):
            name = f"{NEW}-{number}"
            assert (await client.put(path, params={"name": name})).status_code == HTTPStatus.OK
            assert (await client.get(ROLES_PATH, params={"name": name})).json() == {"count": ONE_ROLE}

        assert len(polls) > before
    assert set(polls) == {NO_ROLE}
