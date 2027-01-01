"""
The contract of the fixtures an application overrides, as the docstring of the fixtures package states it.

One test per row of that table. This module overrides every fixture of the table that a module can override at once, as
an application's own conftest may; the database fixtures are overridden in a pytest run of their own, and so is
`kwik_user_columns`, in `tests/own_models/test_seeding.py`.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, NoReturn

import pytest
from sqlalchemy import func, inspect, select

from kwik.database import create_async_session
from kwik.testing import IdentityAwareTestClient
from kwik.testing import fixtures as fixtures_package
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, rolled_back_session
from kwik.testing.seed import load_user
from tests.app_models import Role, User
from tests.testing.inner_run import LIMIT_SECONDS
from tests.testing.role_app import (
    CALLER_PATH,
    ROLES_PATH,
    count_roles,
    count_roles_outside,
    database_store,
    role_application,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import AsyncGenerator, Callable, Generator

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.applications import Kwik
    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

ROLE_NAME = "kwik-test-override"
REQUEST_ROLE_NAME = "kwik-test-override-request"
OVERRIDDEN = "overridden"
CLIENT_HEADER = "x-from-override"
OWN_THREAD_PREFIX = "kwik-test-own"
TABLE_ROWS = (
    "postgres",
    "settings",
    "engine",
    "kwik_schema",
    "kwik_user_columns",
    "admin_user",
    "regular_user",
    "session",
    "kwik_app",
    "auth_store",
    "client",
    "kwik_allowed_thread_prefixes",
    "sync_engine",
    "sync_session",
    "sibling_session",
    "task_runner",
    "client.sibling",
    "concurrent_client",
)


@pytest.fixture(scope="session")
async def admin_user(admin_user: User, engine: AsyncEngine) -> User:
    """Return the seeded admin as the application would load it: another object, through a session of its own."""
    async with create_async_session(engine) as session:
        return await load_user(session, admin_user.id)


@pytest.fixture(scope="session")
def regular_user(admin_user: User) -> User:
    """Return a committed user that is not the plugin's regular one."""
    return admin_user


@pytest.fixture
async def session(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    admin_user: User,
) -> AsyncGenerator[KwikAsyncSession]:
    """Return a rolled-back session with a row the application adds for every test."""
    async with rolled_back_session(engine) as session:
        session.info[OVERRIDDEN] = True
        session.add(Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
        await session.flush()
        yield session


@pytest.fixture(scope="session")
def auth_store() -> NoReturn:
    """Fail the test that asks for it: only the plugin's own `kwik_app` does, and this module overrides that."""
    pytest.fail("the application has a store of its own")


@pytest.fixture(scope="session")
def lifespan_starts() -> list[str]:
    """Return the list to which the application of this module adds an entry when it starts."""
    return []


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings, lifespan_starts: list[str]) -> Kwik:
    """Return an application whose auth sessions are in the database, on the session of each request."""
    kwik = role_application(
        settings, auth_session_store_factory=database_store, seed_db=recording_seed(lifespan_starts)
    )
    assert kwik.app.state.auth_session_store is None
    return kwik


@pytest.fixture(scope="session")
def kwik_allowed_thread_prefixes() -> tuple[str, ...]:
    """Allow the threads of the application besides the default ones."""
    return (*DEFAULT_ALLOWED_THREAD_PREFIXES, OWN_THREAD_PREFIX)


@pytest.fixture
async def client(client: KwikClient) -> AsyncGenerator[KwikClient]:
    """Return the plugin's client with a header the application needs."""
    client.headers[CLIENT_HEADER] = OVERRIDDEN
    yield client
    assert not client.is_closed


@pytest.fixture
def start_own_thread() -> Generator[Callable[[], threading.Thread]]:
    """Return a function that starts a thread of the application, which outlives the test's client."""
    import threading  # noqa: PLC0415 - named above for the annotations only

    release = threading.Event()
    threads: list[threading.Thread] = []

    def start() -> threading.Thread:
        threads.append(threading.Thread(name=f"{OWN_THREAD_PREFIX}-1", target=release.wait))
        threads[-1].start()
        return threads[-1]

    yield start
    alive = [thread.is_alive() for thread in threads]
    release.set()
    for thread in threads:
        thread.join()
    assert all(alive)


def recording_seed(starts: list[str]) -> Callable[..., object]:
    """Return a seed that writes nothing and adds an entry to `starts`."""

    async def seed(_session: KwikAsyncSession, _settings: BaseKwikSettings) -> None:
        starts.append("started")

    return seed


DATABASE_OVERRIDES = '''
from kwik.database import create_async_engine


@pytest.fixture(scope="session")
def settings(settings):
    """Extend the settings, which read the address from `postgres`."""
    return settings.model_copy(update={"PROJECT_NAME": "overridden"})


@pytest.fixture(scope="session")
async def engine(settings):
    """Make the application's own pooled engine."""
    engine = create_async_engine(settings)
    engine.sync_engine.dialect.overridden = True
    yield engine
    await engine.dispose()
'''
DATABASE_TEST = """
from sqlalchemy import func, select

from kwik.models.plain import User


async def test_session(session, engine, settings, admin_user):
    assert settings.PROJECT_NAME == "overridden"
    assert session.bind.engine is engine
    assert engine.sync_engine.dialect.overridden
    assert await session.scalar(select(func.count()).select_from(User).where(User.id == admin_user.id)) == 1


async def test_client(client, kwik_app):
    assert client.app is kwik_app.app
    assert (await client.get("/api/v1/openapi.json")).json()["info"]["title"] == "overridden"
"""


async def test_database_fixtures(inner_project: pytest.Pytester, session: KwikAsyncSession, admin_user: User) -> None:
    """`postgres`, `settings`, `engine`, `kwik_schema`: another run uses this one's database and leaves its tables."""
    with inner_project.path.joinpath("conftest.py").open("a", encoding="utf-8") as conftest:
        conftest.write(DATABASE_OVERRIDES)
    inner_project.makepyfile(DATABASE_TEST)

    result = inner_project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=2)
    assert await session.scalar(select(func.count()).select_from(User).where(User.id == admin_user.id)) == 1


async def test_seeded_users(admin_user: User, regular_user: User, admin_context: UserCtx) -> None:
    """`admin_user`, `regular_user`: any committed user will do, and the other fixtures take it."""
    assert regular_user is admin_user
    assert inspect(admin_user).detached
    assert admin_context.user is admin_user
    assert await admin_context.session.get(User, admin_user.id) is not None


async def test_session(client: KwikClient, session: KwikAsyncSession, engine: AsyncEngine, admin_user: User) -> None:
    """`session`: the application sees its rows through sessions of its own, whose commits stay on the connection."""
    assert client.kwik_session is session
    assert session.info[OVERRIDDEN]
    assert (await client.get(ROLES_PATH, params={"name": ROLE_NAME})).json() == {"count": 1}

    await client.post(ROLES_PATH, params={"name": REQUEST_ROLE_NAME, "creator_id": admin_user.id})

    for name in (ROLE_NAME, REQUEST_ROLE_NAME):
        assert await count_roles(session, name) == 1
        assert await count_roles_outside(engine, name) == 0


@pytest.mark.parametrize("run", ["first", "second"])
async def test_kwik_app(client: KwikClient, kwik_app: Kwik, lifespan_starts: list[str], run: str) -> None:  # noqa: ARG001 - runs the same test twice
    """`kwik_app`: `client` calls it, and its lifespan starts once per worker, for the first test that uses it."""
    assert client.app is kwik_app.app
    assert lifespan_starts == ["started"]


async def test_auth_store(client: KwikClient, session: KwikAsyncSession, regular_user: User) -> None:
    """`auth_store`: an application that builds its store per request never asks for it."""
    response = await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH)

    assert response.status_code == HTTPStatus.OK
    assert response.json()["user_id"] == regular_user.id
    assert client.app.state.auth_session_store is None
    assert not session.new


async def test_client(client: KwikClient, session: KwikAsyncSession, admin_user: User) -> None:
    """`client`: an override that extends the plugin's keeps its session, its check and its refresh."""
    role = (await session.scalars(select(Role).where(Role.name == ROLE_NAME))).one()

    response = await client.put(f"{ROLES_PATH}/{role.id}", params={"name": OVERRIDDEN})

    assert response.request.headers[CLIENT_HEADER] == OVERRIDDEN
    assert role.name == OVERRIDDEN
    session.add(Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
    with pytest.raises(pytest.fail.Exception, match="not flushed"):
        await client.get(ROLES_PATH, params={"name": ROLE_NAME})


async def test_concurrent_client(
    concurrent_client: KwikClient, kwik_app: Kwik, engine: AsyncEngine, admin_user: User
) -> None:
    """`concurrent_client`: it calls `kwik_app`, whose commits reach neither the worker's database nor the next test."""
    assert concurrent_client.app is kwik_app.app
    parameters = {"name": ROLE_NAME, "creator_id": admin_user.id}

    assert (await concurrent_client.post(ROLES_PATH, params=parameters)).status_code == HTTPStatus.OK

    async with kwik_app.app.state.SessionLocal() as session:
        assert await count_roles(session, ROLE_NAME) == 1
    assert await count_roles_outside(engine, ROLE_NAME) == 0


async def test_kwik_allowed_thread_prefixes(
    start_own_thread: Callable[[], threading.Thread],
    client: KwikClient,  # noqa: ARG001 - its check at the end of the test reads the prefixes
) -> None:
    """`kwik_allowed_thread_prefixes`: a thread of the application may still run when the client's check is made."""
    assert start_own_thread().is_alive()


def test_the_contract_is_documented() -> None:
    """The docstring of the fixtures package has a row for every fixture of the contract."""
    documentation = fixtures_package.__doc__ or ""
    assert [name for name in TABLE_ROWS if f"`{name}`" not in documentation] == []
