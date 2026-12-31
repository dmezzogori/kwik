"""
The six rules of the test session, which the tests of an application rely on.

A test and the application under test have sessions of their own on one database connection, where the transaction of
each is a savepoint. From that follow the rules:

1. What the test adds or changes must be flushed before a request.
2. After a request the columns of the objects the test holds are current. A relationship the test had loaded must be
   loaded again, what the application created is read with a query, and an object whose row is gone raises when read.
3. While a request runs, only the code of that request uses the connection: the test's session and its sibling fail at
   the line that would use it.
4. ``await session.rollback()`` also discards what a request before it committed, if the test's session was in a
   transaction when that request began. Its first statement or flush after a commit begins one.
5. A loader option that an endpoint forgot fails in a test as in production.
6. A session that the application opens during a request shares the transaction of the request's session: what it
   commits is lost when the request is rolled back, and it must end before the request's session commits. A writer
   whose rows have to outlive a failed request buffers them, and in a test writes them in a callback of
   ``client.after_request``.

The application here has kwik's built-in routes and a few of its own. `TestPendingChanges`, `TestRefreshAfterRequests`
and `TestAfterRequest` in ``test_client.py`` have the details of rules 1 and 2 and of the callbacks.
"""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, Request
from sqlalchemy import String, select
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlalchemy.orm import Mapped, mapped_column, selectinload
from sqlalchemy.orm.exc import DetachedInstanceError

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.crud import crud_users
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    NoUserContext,
    Session,
)
from kwik.exceptions import AccessDeniedError, AuthenticationFailedError
from kwik.models import Base
from tests.app_models import Role
from tests.testing.role_app import count_roles

if TYPE_CHECKING:
    import httpx2
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import InMemoryAuthSessionStore
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import PermissionFactory
    from tests.app_models import User

ROLES_PATH = "/api/v1/roles"
OWN_PATH = "/api/v1/own"
NEW_NAME = "kwik-test-new-name"
OTHER_NAME = "kwik-test-other-role"
NEW_PERMISSION = "kwik-test:delete"
WRONG_PASSWORD = "not-the-password"
MAX_LENGTH = 200
NO_ROLE = 0
ONE_ROLE = 1
UNFLUSHED = "not flushed"
NOT_LOADED = f"'{Role.__name__}.permissions' is not available due to lazy='raise'"
STILL_RUNNING = r"PUT {path} is still running.*await the request first"
# How PostgreSQL refuses to end a savepoint that went away with an older one.
SAVEPOINT_IS_GONE = (
    r"(?s)InvalidSavepointSpecification\) savepoint \"(sa_savepoint_\d+)\" does not exist.*RELEASE SAVEPOINT \1\]"
)
# SQLAlchemy's warning about the same, one step earlier.
IGNORE_WARNING = "ignore:nested transaction already deassociated"

own_router = APIRouter(prefix="/own")


class AuditRecord(Base):
    """Something that happened in the application, which is kept also when the request fails."""

    __tablename__ = "kwik_test_audit_record"

    id: Mapped[int] = mapped_column(primary_key=True)
    event: Mapped[str] = mapped_column(String(MAX_LENGTH))


# The emails of failed logins that are not written yet. In production a task writes them, on a session of its own.
failed_logins: list[str] = []


async def write_failed_logins(session: AsyncSession) -> None:
    """Write the buffered failed logins on `session`."""
    session.add_all([AuditRecord(event=email) for email in failed_logins])
    failed_logins.clear()


@own_router.post("/login")
async def login(email: str, password: str, context: NoUserContext) -> None:
    """Check the credentials, and buffer the email when they are wrong."""
    try:
        await crud_users.authenticate(email=email, password=password, context=context)
    except AuthenticationFailedError:
        failed_logins.append(email)
        raise


@own_router.put("/roles/{role_id}")
async def rename_role_slowly(role_id: int, name: str, request: Request, session: Session) -> None:
    """Rename the role, set the state's event `reached`, and end when its event `release` is set."""
    role = await session.get_one(Role, role_id)
    role.name = name
    await session.flush()
    request.app.state.reached.set()
    await request.app.state.release.wait()


@own_router.get("/roles/{role_id}/permissions")
async def read_permission_names(role_id: int, session: Session, *, forget: bool) -> list[str]:
    """Return the names of the role's permissions, or `forget` to load them."""
    statement = select(Role).where(Role.id == role_id)
    if not forget:
        statement = statement.options(selectinload(Role.permissions))
    role = (await session.scalars(statement)).one()
    return sorted(permission.name for permission in role.permissions)


@own_router.delete("/roles/{role_id}")
async def refuse_to_delete_role(role_id: int, request: Request, session: Session) -> None:
    """Record the attempt in a session of its own, which commits, and refuse."""
    role = await session.get_one(Role, role_id)
    async with request.app.state.SessionLocal() as audit_session:
        audit_session.add(AuditRecord(event=role.name))
        await audit_session.commit()
    raise AccessDeniedError


@own_router.post("/roles/{role_id}/records")
async def commit_inside_another_session(role_id: int, request: Request, session: Session) -> None:
    """Commit the request's session while another one, begun after it, is still in its transaction."""
    role = await session.get_one(Role, role_id)
    async with request.app.state.SessionLocal() as audit_session:
        audit_session.add(AuditRecord(event=role.name))
        await audit_session.flush()
        await session.commit()
        await audit_session.commit()


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore) -> Kwik:
    """Return the application: kwik's built-in routes and those above."""
    router = APIRouter()
    router.include_router(own_router)
    router.include_router(api_router)
    return Kwik(settings=settings, api_router=router, auth_session_store=auth_store)


async def recorded_events(session: AsyncSession) -> list[str]:
    """Return the events of the audit records that the session sees."""
    return list(await session.scalars(select(AuditRecord.event)))


async def start_renaming(client: KwikClient, role: Role) -> asyncio.Task[httpx2.Response]:
    """Send a request that renames the role, and return it when the application waits for the event `release`."""
    state = client.app.state
    state.reached, state.release = asyncio.Event(), asyncio.Event()
    request = asyncio.create_task(client.put(f"{OWN_PATH}/roles/{role.id}", params={"name": NEW_NAME}))
    waiting = asyncio.create_task(state.reached.wait())
    await asyncio.wait({request, waiting}, return_when=asyncio.FIRST_COMPLETED)
    if not waiting.done():
        waiting.cancel()
        pytest.fail(f"the request ended without waiting, with status {(await request).status_code}")
    return request


def another_role(role: Role) -> Role:
    """Return a new role."""
    return Role(name=OTHER_NAME, is_active=True, creator_user_id=role.creator_user_id)


async def test_rule_1_a_change_is_flushed_before_a_request(
    client: KwikClient, session: KwikAsyncSession, role: Role, admin_headers: dict[str, str]
) -> None:
    """A change that is not flushed fails the test before the application is called; after a flush it is served."""
    role.name = NEW_NAME
    with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*modified: {Role.__name__} \({role.id}\): name"):
        await client.get(f"{ROLES_PATH}/{role.id}", headers=admin_headers)

    await session.flush()
    response = await client.get(f"{ROLES_PATH}/{role.id}", headers=admin_headers)

    assert response.json()["name"] == NEW_NAME


class TestRule2:
    """What a request did shows in the objects the test holds, except for what must be loaded again."""

    async def test_columns_are_current(
        self, client: KwikClient, role: Role, admin_user: User, admin_headers: dict[str, str]
    ) -> None:
        """Also the columns that the application did not get from the request."""
        assert role.last_modifier_user_id is None

        response = await client.put(f"{ROLES_PATH}/{role.id}", json={"name": NEW_NAME}, headers=admin_headers)

        assert response.status_code == HTTPStatus.OK
        assert role.name == NEW_NAME
        assert role.last_modifier_user_id == admin_user.id

    async def test_a_loaded_collection_must_be_loaded_again(
        self,
        client: KwikClient,
        session: KwikAsyncSession,
        role_with_permissions: Role,
        permission_factory: PermissionFactory,
        admin_headers: dict[str, str],
    ) -> None:
        """The request unloads it, whatever it did; a refresh that names the collection shows what is in it now."""
        role = role_with_permissions
        names = {permission.name for permission in role.permissions}
        permission = await permission_factory(name=NEW_PERMISSION)

        await client.post(
            f"{ROLES_PATH}/{role.id}/permissions", json={"permission_id": permission.id}, headers=admin_headers
        )

        with pytest.raises(InvalidRequestError, match=NOT_LOADED):
            _ = role.permissions
        await session.refresh(role, ["permissions"])
        assert {permission.name for permission in role.permissions} == names | {NEW_PERMISSION}

    async def test_a_row_of_the_application_is_queried_and_can_go_away(
        self, client: KwikClient, session: KwikAsyncSession, admin_headers: dict[str, str]
    ) -> None:
        """A query finds what a request created; once another one deleted it, the object raises and has no row."""
        await client.post(f"{ROLES_PATH}/", json={"name": NEW_NAME, "is_active": True}, headers=admin_headers)
        role = (await session.scalars(select(Role).where(Role.name == NEW_NAME))).one()

        await client.delete(f"{ROLES_PATH}/{role.id}", headers=admin_headers)

        with pytest.raises(DetachedInstanceError):
            _ = role.name
        assert await session.get(Role, role.id) is None


class TestRule3:
    """A session that is used while a request runs would end the savepoint of the other one with its own."""

    async def test_a_write_during_a_request_is_refused(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """The transaction of the test is the older one, and its end would take that of the request away."""
        request = await start_renaming(client, role)

        session.add(another_role(role))
        with pytest.raises(pytest.fail.Exception, match=STILL_RUNNING.format(path=f"{OWN_PATH}/roles/{role.id}")):
            await session.commit()

        client.app.state.release.set()
        assert (await request).status_code == HTTPStatus.OK
        await session.commit()
        assert await count_roles(session, OTHER_NAME) == ONE_ROLE

    async def test_a_read_during_a_request_is_refused(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """The transaction of the request is the older one, and its end would take the one of the read away."""
        await session.commit()
        request = await start_renaming(client, role)

        with pytest.raises(pytest.fail.Exception, match=STILL_RUNNING.format(path=f"{OWN_PATH}/roles/{role.id}")):
            await count_roles(session, NEW_NAME)

        client.app.state.release.set()
        assert (await request).status_code == HTTPStatus.OK
        assert await count_roles(session, NEW_NAME) == ONE_ROLE
        await session.commit()

    async def test_the_same_write_after_the_request_is_kept(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """Once the request has ended, the test's session can write and commit."""
        request = await start_renaming(client, role)
        client.app.state.release.set()
        assert (await request).status_code == HTTPStatus.OK

        session.add(another_role(role))
        await session.commit()

        assert await count_roles(session, OTHER_NAME) == ONE_ROLE
        assert role.name == NEW_NAME


class TestRule4:
    """A rollback of the test's session undoes its transaction, and with it the requests that began inside that."""

    async def test_a_rollback_discards_what_requests_committed(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, admin_headers: dict[str, str]
    ) -> None:
        """The request committed inside the transaction in which the test had flushed `role`, which goes too."""
        name = role.name
        response = await client.post(
            f"{ROLES_PATH}/", json={"name": NEW_NAME, "is_active": True}, headers=admin_headers
        )
        assert response.status_code == HTTPStatus.OK
        assert await count_roles(session, NEW_NAME) == ONE_ROLE

        await session.rollback()

        assert await count_roles(session, NEW_NAME) == NO_ROLE
        assert await count_roles(session, name) == NO_ROLE

    async def test_a_commit_before_the_request_keeps_them(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, admin_headers: dict[str, str]
    ) -> None:
        """The session is in no transaction then, so only what the test did after the request is discarded."""
        name = role.name
        await session.commit()
        await client.post(f"{ROLES_PATH}/", json={"name": NEW_NAME, "is_active": True}, headers=admin_headers)
        session.add(another_role(role))
        await session.flush()

        await session.rollback()

        assert await count_roles(session, OTHER_NAME) == NO_ROLE
        assert await count_roles(session, NEW_NAME) == ONE_ROLE
        assert await count_roles(session, name) == ONE_ROLE

    async def test_a_query_between_the_commit_and_the_request_discards_them(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, admin_headers: dict[str, str]
    ) -> None:
        """The query begins a transaction, in which the request commits; what the test committed before is kept."""
        name = role.name
        await session.commit()
        assert await count_roles(session, name) == ONE_ROLE
        response = await client.post(
            f"{ROLES_PATH}/", json={"name": NEW_NAME, "is_active": True}, headers=admin_headers
        )
        assert response.status_code == HTTPStatus.OK

        await session.rollback()

        assert await count_roles(session, NEW_NAME) == NO_ROLE
        assert await count_roles(session, name) == ONE_ROLE


async def test_rule_5_a_forgotten_loader_option_fails(client: KwikClient, role_with_permissions: Role) -> None:
    """The endpoint has a session of its own: what the test has loaded does not help it. With the option it works."""
    names = sorted(permission.name for permission in role_with_permissions.permissions)
    path = f"{OWN_PATH}/roles/{role_with_permissions.id}/permissions"
    with pytest.raises(InvalidRequestError, match=NOT_LOADED):
        await client.get(path, params={"forget": True})
    response = await client.sibling(raise_server_exceptions=False).get(path, params={"forget": True})
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    assert (await client.get(path, params={"forget": False})).json() == names


class TestRule6:
    """The sessions that the application opens during a request are not independent of it in a test."""

    async def test_a_commit_is_lost_when_the_request_is_rolled_back(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """In production the record would be there: a test that needs this uses ``concurrent_client``."""
        response = await client.delete(f"{OWN_PATH}/roles/{role.id}")

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert await recorded_events(session) == []

    @pytest.mark.filterwarnings(IGNORE_WARNING)
    async def test_another_session_ends_before_that_of_the_request(self, client: KwikClient, role: Role) -> None:
        """The commit of the request's session ends the savepoint of the one begun inside it."""
        with pytest.raises(OperationalError, match=SAVEPOINT_IS_GONE):
            await client.post(f"{OWN_PATH}/roles/{role.id}/records")

    async def test_a_buffered_writer_records_a_failed_login(
        self, client: KwikClient, session: KwikAsyncSession, settings: BaseKwikSettings
    ) -> None:
        """The callback writes after the request was rolled back, on the test's session."""
        client.after_request(write_failed_logins)

        response = await client.post(
            f"{OWN_PATH}/login", params={"email": settings.FIRST_SUPERUSER, "password": WRONG_PASSWORD}
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert await recorded_events(session) == [settings.FIRST_SUPERUSER]
