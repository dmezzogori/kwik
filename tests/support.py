"""
Helpers and fixtures of the 2.0 test suite, a plugin that its root conftest activates.

`inactive_user` is a deactivated user, added to the test's session by `user_factory`.

`count_statements` counts the statements a test sends to the database through the `session` fixture's connection,
leaving out the refresh statements (see `kwik.testing.is_refresh`) and SAVEPOINT control.

`running` runs an application's lifespan around a block, and `serving` gives a client of an application with a router.
`converse` sends texts to a WebSocket. `admin_headers_for` returns the headers of requests as a user.

`environment_without_colours` is for a process whose output a test reads.

`Forwarder` is a port in front of the database that can hang, as a network does that loses everything.

`until_one_waits` returns when a transaction waits for another one in the database. `end_statement` ends a statement
that the server may still run after the test has interrupted it.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, text

from kwik.applications import Kwik
from kwik.testing import IdentityAwareTestClient, KwikClient
from kwik.testing.fixtures import bind_app_sessions
from kwik.testing.fixtures.core_fixtures import _ADMIN_EMAIL
from kwik.testing.lifespan import LifespanTask
from kwik.testing.query_counting import captured_statements
from tests.app_models import User

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Mapping

    from fastapi import APIRouter, FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from starlette.types import ASGIApp, Message

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory

__all__ = ["count_statements", "inactive_user"]

INACTIVE_EMAIL = "inactive-user@example.com"
INACTIVE_PASSWORD = "inactivepassword123"
# Only ends a test that would otherwise hang.
WAIT_LIMIT = 30.0
POLL_SECONDS = 0.02
NORMAL_CLOSURE = 1000
# A client of PostgreSQL begins with the length of its message in four bytes and the version of the protocol in two: 3,
# or 1234 when it asks for an encryption or for the end of a statement.
_HEAD_BYTES = 6
_PROTOCOL = slice(4, _HEAD_BYTES)
_PROTOCOLS = {(3).to_bytes(2), (1234).to_bytes(2)}
_CHUNK_BYTES = 65536
WAITING = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
# Waits up to 10 seconds for each connection to end.
END_STATEMENT = text(
    "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
    "WHERE datname = current_database() AND query = :statement"
)


@asynccontextmanager
async def running(app: FastAPI) -> AsyncGenerator[None]:
    """Run the lifespan of `app`, in a task of its own, around the block."""
    lifespan = LifespanTask(app)
    await lifespan.start()
    try:
        yield
    finally:
        await lifespan.stop()


@asynccontextmanager
async def serving(
    router: APIRouter, settings: BaseKwikSettings, session: KwikAsyncSession
) -> AsyncGenerator[IdentityAwareTestClient]:
    """Give a client of an application with `router`, whose sessions are on the connection of `session`."""
    app = Kwik(settings=settings, api_router=router).app
    async with running(app), bind_app_sessions(app, session), KwikClient(app) as client:
        yield IdentityAwareTestClient(client)


async def converse(
    app: ASGIApp, path: str, *texts: str, query: str = "", headers: Mapping[str, str] | None = None
) -> list[Message]:
    """Open a WebSocket at `path`, send each of `texts` and leave; return what the application sent."""
    incoming: list[Message] = [
        {"type": "websocket.connect"},
        *({"type": "websocket.receive", "text": sent} for sent in texts),
        {"type": "websocket.disconnect", "code": NORMAL_CLOSURE},
    ]
    outgoing: list[Message] = []

    async def receive() -> Message:
        return incoming.pop(0)

    async def send(message: Message) -> None:
        outgoing.append(dict(message))

    scope: Mapping[str, Any] = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            *((name.encode(), value.encode()) for name, value in (headers or {}).items()),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
        "state": {},
    }
    await app(dict(scope), receive, send)
    return outgoing


def environment_without_colours() -> dict[str, str]:
    """
    Return the environment of this process for another one whose output nobody sees in colours.

    loguru colours the output of some CI services, although it is no terminal. It goes by whether a variable is there,
    whatever its value, and before 0.8.0 it does not know `NO_COLOR`.
    """
    return {name: value for name, value in os.environ.items() if name != "CI"} | {"NO_COLOR": "1"}


class Forwarder:
    """
    A port on this host that passes everything on to a database, as long as `flows` is set.

    `connections` counts those that speak to a database, and no others are passed on: some programs look at each port
    that is opened on their computer, and send it an HTTP request.
    """

    def __init__(self, settings: BaseKwikSettings) -> None:
        """Take the settings of the database."""
        self.host, self.target = settings.POSTGRES_SERVER, int(settings.POSTGRES_PORT)
        self.settings = settings
        self.flows = asyncio.Event()
        self.flows.set()
        self.connections = 0
        self._server: asyncio.Server | None = None
        self._pipes: set[asyncio.Task[None]] = set()

    def in_front_of(self, port: int, **changes: object) -> BaseKwikSettings:
        """Return the settings of an application that connects to `port` in the place of the database."""
        given = self.settings.model_dump(exclude={"SQLALCHEMY_DATABASE_URI"})
        address = {"POSTGRES_SERVER": "127.0.0.1", "POSTGRES_PORT": str(port)}
        return type(self.settings).model_validate(given | address | changes)

    async def start(self, port: int = 0) -> int:
        """Begin to listen, and return the port."""
        self._server = await asyncio.start_server(self._forward, "127.0.0.1", port)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Close the port and every connection."""
        for pipe in self._pipes:
            pipe.cancel()
        await asyncio.gather(*self._pipes, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            self._server.close_clients()

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Connect a client with the database, when it has begun as one of PostgreSQL does."""
        try:
            head = await reader.readexactly(_HEAD_BYTES)
        except asyncio.IncompleteReadError, ConnectionError:
            head = b""
        if head[_PROTOCOL] not in _PROTOCOLS:
            writer.close()
            return
        self.connections += 1
        far_reader, far_writer = await asyncio.open_connection(self.host, self.target)
        for source, target, first in ((reader, far_writer, head), (far_reader, writer, b"")):
            pipe = asyncio.create_task(self._pipe(source, target, first))
            self._pipes.add(pipe)
            pipe.add_done_callback(self._pipes.discard)

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, first: bytes) -> None:
        """Pass on what was read already and what comes, or keep it while nothing flows."""
        try:
            data = first or await reader.read(_CHUNK_BYTES)
            while data:
                await self.flows.wait()
                writer.write(data)
                await writer.drain()
                data = await reader.read(_CHUNK_BYTES)
        except ConnectionError:
            pass
        finally:
            writer.close()


@asynccontextmanager
async def forwarding(settings: BaseKwikSettings) -> AsyncGenerator[Forwarder]:
    """Give a `Forwarder` in front of the database of `settings`, and stop it after the block."""
    forwarder = Forwarder(settings)
    try:
        yield forwarder
    finally:
        await forwarder.stop()


async def admin_id(session: AsyncSession) -> int:
    """Return the id of the seeded admin user."""
    return (await session.scalars(select(User.id).where(User.email == _ADMIN_EMAIL))).one()


async def admin_headers_for(client: KwikClient, user: User) -> dict[str, str]:
    """Return the headers with which a request of `client` is made as `user`, usually the seeded admin."""
    return {"Authorization": f"Bearer {await IdentityAwareTestClient(client).token_for(user)}"}


async def until_one_waits(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Return when a transaction in the database of `sessions` waits for the lock of another one."""
    async with asyncio.timeout(WAIT_LIMIT):
        while True:
            async with sessions() as session:
                if await session.scalar(WAITING):
                    return
            await asyncio.sleep(POLL_SECONDS)


async def end_statement(session: AsyncSession, statement: str) -> None:
    """
    End the connections to the database of `session` whose last statement is `statement`, and wait until they are gone.

    PostgreSQL drops a request to cancel that arrives before it has read the statement. The client then closes its
    connection, but the server goes on with the statement and keeps the locks of its transaction: a later test could
    not clone the database, and the test session could not drop the tables.
    """
    await session.execute(END_STATEMENT, {"statement": statement})


@pytest.fixture
def count_statements(session: KwikAsyncSession) -> Generator[Callable[[], int]]:
    """
    Return a callable giving the number of statements sent on the connection of `session` since the fixture started.

    Refresh statements and SAVEPOINT control are left out. The application's sessions that `bind_app_sessions` puts
    on the same connection are counted too.
    """
    with captured_statements(session.get_bind()) as statements:
        yield lambda: len(statements)


@pytest.fixture
async def inactive_user(user_factory: UserFactory) -> User:
    """Return a deactivated user, flushed in the test's session, with a password of its own."""
    return await user_factory(
        name="inactive",
        email=INACTIVE_EMAIL,
        password=INACTIVE_PASSWORD,
        is_active=False,
    )
