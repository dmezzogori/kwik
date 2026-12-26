"""
The authentication dependencies check the bearer token once and load the user once per request.

Each test builds a plain FastAPI application with kwik's exception handler and settings on its state, binds the
application's sessions to the test's rolled-back session, and calls it with `KwikClient`.
"""

from __future__ import annotations

import hashlib
import secrets
from contextlib import nullcontext
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request

from kwik.auth import InMemoryAuthSessionStore, open_session, revoke_session
from kwik.core.enum import Permissions
from kwik.crud import Context, crud_users
from kwik.dependencies import (
    Session,
    UserContext,
    current_token,
    current_user,
    forbid_privilege_escalation,
    has_any_permission,
    has_permission,
    resolved_user,
)
from kwik.dependencies.api_key import _verify_api_key
from kwik.exceptions import AccessDeniedError, KwikError, kwik_exception_handler
from kwik.models import ApiKey
from kwik.security import create_token, decode_token
from kwik.testing import Scenario
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSession
    from kwik.database import KwikAsyncSession
    from kwik.models import Permission, User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import PermissionFactory, UserFactory

TOKEN_PATH = "/token"
ME_PATH = "/me"
CHECKED_PATH = "/checked"
KEYED_PATH = "/keyed"
KEYED_USER_PATH = "/keyed/current-user"
KEYED_TOKEN_PATH = "/keyed/current-token"
KEYED_CONTEXT_PATH = "/keyed/user-context"
SESSION_PATH = "/session"
SEVERAL_PATH = "/several"
REQUIRED = Permissions.impersonification
INACTIVE_DETAIL = "Inactive user"
MISSING_BEARER_DETAIL = "Not authenticated"
KEY_PREFIX = "kwk_"
KEY_BYTES = 48
SUFFIX_LENGTH = 4
ONE_CALL = 1


class CountingStore(InMemoryAuthSessionStore):
    """An in-memory store that counts its reads."""

    def __init__(self) -> None:
        """Create an empty store with no reads counted."""
        super().__init__()
        self.reads = 0

    async def get(self, session_id: str) -> AuthSession | None:
        """Count the read, then return the record."""
        self.reads += 1
        return await super().get(session_id)


def bearer(raw_token: str) -> dict[str, str]:
    """Return an Authorization header carrying `raw_token`."""
    return {"Authorization": f"Bearer {raw_token}"}


def auth_probe_app(settings: BaseKwikSettings) -> FastAPI:
    """Return an application with a token-only route, a user route, a permission route and API-key routes."""
    app = FastAPI()
    app.state.settings = settings
    app.add_exception_handler(KwikError, kwik_exception_handler)

    @app.get(TOKEN_PATH)
    async def token_route(token: current_token) -> dict[str, int | None]:
        return {"sub": token.sub}

    @app.get(ME_PATH)
    async def me_route(user: current_user) -> dict[str, int]:
        return {"id": user.id}

    @app.get(CHECKED_PATH, dependencies=[has_permission(REQUIRED)])
    async def checked_route(token: current_token, user: current_user, resolved: resolved_user) -> dict[str, int]:
        assert resolved is user
        return {"sub": token.sub or 0, "id": user.id}

    keyed = APIRouter(dependencies=[Depends(_verify_api_key)])

    @keyed.get(KEYED_PATH, dependencies=[has_permission(REQUIRED)])
    async def keyed_route(user: resolved_user) -> dict[str, int]:
        return {"id": user.id}

    @keyed.get(KEYED_USER_PATH)
    async def keyed_user_route(user: current_user) -> dict[str, int]:
        return {"id": user.id}

    @keyed.get(KEYED_TOKEN_PATH)
    async def keyed_token_route(token: current_token) -> dict[str, int | None]:
        return {"sub": token.sub}

    @keyed.get(KEYED_CONTEXT_PATH)
    async def keyed_context_route(context: UserContext) -> dict[str, int]:
        return {"id": context.user.id}

    app.include_router(keyed)
    return app


@pytest.fixture
def user_loads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record the id of every user `crud_users.get` loads while the test runs."""
    loads: list[object] = []
    load = crud_users.get

    async def counting_get(*, entity_id: object, context: object) -> object:
        loads.append(entity_id)
        return await load(entity_id=entity_id, context=context)

    monkeypatch.setattr(crud_users, "get", counting_get)
    return loads


@pytest.fixture
def app(settings: BaseKwikSettings) -> FastAPI:
    """Return the application of `auth_probe_app`."""
    return auth_probe_app(settings)


@pytest.fixture
async def client(app: FastAPI, session: KwikAsyncSession) -> AsyncGenerator[KwikClient, None]:
    """Return a client for `app`, its sessions bound to the test's session."""
    async with bind_app_sessions(app, session), KwikClient(app) as test_client:
        yield test_client


async def add_api_key(session: AsyncSession, user: User) -> str:
    """Add an API key for `user` to `session` and return its plaintext."""
    plaintext = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    session.add(
        ApiKey(
            user_id=user.id,
            name="Dependency test key",
            prefix=KEY_PREFIX,
            key_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
            key_suffix=plaintext[-SUFFIX_LENGTH:],
        )
    )
    await session.flush()
    return plaintext


async def test_store_is_read_once_and_user_loaded_once(
    app: FastAPI, client: KwikClient, settings: BaseKwikSettings, admin_user: User, user_loads: list[object]
) -> None:
    """A route asking for the token, the user, the resolved user and a permission reads the store and the user once."""
    store = CountingStore()
    app.state.auth_session_store = store
    issued = await open_session(user_id=admin_user.id, settings=settings, store=store)

    response = await client.get(CHECKED_PATH, headers=bearer(issued.access_token))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"sub": admin_user.id, "id": admin_user.id}
    assert store.reads == ONE_CALL
    assert user_loads == [admin_user.id]


async def test_token_only_route_loads_no_user(
    client: KwikClient,
    settings: BaseKwikSettings,
    admin_user: User,
    user_loads: list[object],
    count_statements: Callable[[], int],
) -> None:
    """A route that asks only for the token does not touch the database for the user."""
    issued = create_token(user_id=admin_user.id, settings=settings)

    response = await client.get(TOKEN_PATH, headers=bearer(issued.access_token))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"sub": admin_user.id}
    assert user_loads == []
    assert count_statements() == 0


async def test_deactivated_user_passes_a_token_only_route(
    client: KwikClient, settings: BaseKwikSettings, inactive_user: User
) -> None:
    """A deactivated user's token still passes a token-only route, and is refused where the user is loaded."""
    issued = create_token(user_id=inactive_user.id, password_hash=inactive_user.hashed_password, settings=settings)

    token_response = await client.get(TOKEN_PATH, headers=bearer(issued.access_token))
    me_response = await client.get(ME_PATH, headers=bearer(issued.access_token))

    assert token_response.status_code == HTTPStatus.OK
    assert token_response.json() == {"sub": inactive_user.id}
    assert me_response.status_code == HTTPStatus.UNAUTHORIZED
    assert me_response.json()["detail"] == INACTIVE_DETAIL


async def test_api_key_wins_over_a_stale_bearer_without_a_store_read(
    app: FastAPI,
    client: KwikClient,
    session: KwikAsyncSession,
    admin_user: User,
    user_loads: list[object],
) -> None:
    """With a valid API key, the token of a revoked session sent with it is not checked or used to load a user."""
    settings = app.state.settings
    store = CountingStore()
    app.state.auth_session_store = store
    stale = await open_session(user_id=admin_user.id, settings=settings, store=store)
    session_id = decode_token(token=stale.access_token, settings=settings).sid
    assert session_id is not None
    await revoke_session(session_id=session_id, store=store)
    plaintext = await add_api_key(session, admin_user)

    response = await client.get(KEYED_PATH, headers={"X-API-Key": plaintext, **bearer(stale.access_token)})

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"id": admin_user.id}
    assert store.reads == 0
    assert user_loads == []


@pytest.mark.parametrize("path", [KEYED_USER_PATH, KEYED_TOKEN_PATH, KEYED_CONTEXT_PATH])
async def test_bearer_dependencies_refuse_a_request_an_api_key_authenticated(  # noqa: PLR0913, PLR0917
    app: FastAPI,
    client: KwikClient,
    session: KwikAsyncSession,
    admin_user: User,
    regular_user: User,
    user_loads: list[object],
    path: str,
) -> None:
    """
    With a valid API key, the dependencies that need the bearer token ignore a valid one sent with it.

    The API key alone decides who made the request: `resolved_user` returns the key's user, not the bearer's.
    """
    store = CountingStore()
    app.state.auth_session_store = store
    issued = await open_session(user_id=regular_user.id, settings=app.state.settings, store=store)
    headers = {"X-API-Key": await add_api_key(session, admin_user), **bearer(issued.access_token)}

    refused = await client.get(path, headers=headers)
    resolved = await client.get(KEYED_PATH, headers=headers)

    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert refused.json()["detail"] == MISSING_BEARER_DETAIL
    assert resolved.status_code == HTTPStatus.OK
    assert resolved.json() == {"id": admin_user.id}
    assert store.reads == 0
    assert user_loads == []


async def test_impersonation_loads_the_user_and_the_impersonator_once_each(
    app: FastAPI,
    client: KwikClient,
    admin_user: User,
    regular_user: User,
    user_loads: list[object],
) -> None:
    """Under impersonation, several user dependencies of one route share one load of each of the two accounts."""

    @app.get(SEVERAL_PATH)
    async def several_route(user: current_user, resolved: resolved_user, context: UserContext) -> dict[str, int]:
        assert resolved is user
        assert context.user is user
        return {"id": user.id}

    issued = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=app.state.settings)

    response = await client.get(SEVERAL_PATH, headers=bearer(issued.access_token))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"id": regular_user.id}
    assert user_loads == [regular_user.id, admin_user.id]


async def test_token_for_a_deleted_user_is_403(
    client: KwikClient, session: KwikAsyncSession, settings: BaseKwikSettings, user_factory: UserFactory
) -> None:
    """A token whose user was deleted after it was issued gets 403 on user and permission routes, not a 500."""
    user = await user_factory(name="deleted")
    issued = create_token(user_id=user.id, password_hash=user.hashed_password, settings=settings)
    await session.delete(user)
    await session.flush()

    me_response = await client.get(ME_PATH, headers=bearer(issued.access_token))
    checked_response = await client.get(CHECKED_PATH, headers=bearer(issued.access_token))

    assert me_response.status_code == HTTPStatus.FORBIDDEN
    assert checked_response.status_code == HTTPStatus.FORBIDDEN


async def test_store_factory_needs_no_override(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """A store factory on the application state runs once per request, with it, its session and the settings."""
    store = InMemoryAuthSessionStore()
    calls: list[tuple[Request, AsyncSession, BaseKwikSettings]] = []

    def factory(request: Request, app_session: AsyncSession, app_settings: BaseKwikSettings) -> object:
        calls.append((request, app_session, app_settings))
        return store

    app = auth_probe_app(settings)
    app.state.auth_session_store_factory = factory
    seen: list[AsyncSession] = []

    @app.get(SESSION_PATH)
    async def session_route(token: current_token, app_session: Session) -> dict[str, int | None]:
        seen.append(app_session)
        return {"sub": token.sub}

    with_session = await open_session(user_id=admin_user.id, settings=settings, store=store)
    without_session = create_token(user_id=admin_user.id, settings=settings)

    async with bind_app_sessions(app, session), KwikClient(app) as client:
        accepted = await client.get(SESSION_PATH, headers=bearer(with_session.access_token))
        refused = await client.get(TOKEN_PATH, headers=bearer(without_session.access_token))

    assert app.dependency_overrides == {}
    assert accepted.status_code == HTTPStatus.OK
    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert all(isinstance(request, Request) for request, _, _ in calls)
    assert [request.url.path for request, _, _ in calls] == [SESSION_PATH, TOKEN_PATH]
    _, factory_session, factory_settings = calls[0]
    assert factory_session is seen[0]
    assert factory_settings is settings


class _ReplacedCRUDUsers(type(crud_users)):
    """A replacement class for `crud_users` that grants nothing and records what it is asked."""

    asked: list[tuple[str, ...]]
    listed: list[int]

    async def has_permissions(self, *, user: User, permissions: Sequence[str], context: object) -> bool:  # noqa: ARG002
        """Record the permissions asked for and refuse them all."""
        type(self).asked.append(tuple(permissions))
        return False

    async def get_permissions(self, *, user: User, context: object) -> list[Permission]:  # noqa: ARG002
        """Record the user whose permissions are listed and list none."""
        type(self).listed.append(user.id)
        return []


@pytest.fixture
def replaced_crud_users() -> Iterator[type[_ReplacedCRUDUsers]]:
    """Replace the class of `crud_users` for the test, as an application may, and restore it afterwards."""
    original = type(crud_users)
    _ReplacedCRUDUsers.asked = []
    _ReplacedCRUDUsers.listed = []
    crud_users.__class__ = _ReplacedCRUDUsers
    try:
        yield _ReplacedCRUDUsers
    finally:
        crud_users.__class__ = original


async def test_replaced_crud_users_class_is_honoured_by_has_permission(
    client: KwikClient,
    settings: BaseKwikSettings,
    admin_user: User,
    replaced_crud_users: type[_ReplacedCRUDUsers],
) -> None:
    """`has_permission` asks the replaced class, so its refusal stands even for the admin."""
    issued = create_token(user_id=admin_user.id, settings=settings)

    response = await client.get(CHECKED_PATH, headers=bearer(issued.access_token))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert replaced_crud_users.asked == [(REQUIRED,)]


@pytest.mark.parametrize("gate", [has_permission, has_any_permission])
def test_a_gate_without_a_permission_is_refused_where_it_is_declared(gate: Callable[..., object]) -> None:
    """An empty gate would let every signed-in user pass, as with the names of a tuple that turned out empty."""
    nothing: tuple[str, ...] = ()

    with pytest.raises(ValueError, match="at least one permission"):
        gate(*nothing)


@pytest.mark.parametrize(
    ("held", "passes"), [(("a:read",), True), (("b:read",), True), (("a:read", "b:read"), True), (("c:read",), False)]
)
async def test_any_of_several_permissions_is_enough(
    session: KwikAsyncSession, admin_user: User, held: tuple[str, ...], *, passes: bool
) -> None:
    """`has_any_permission` lets the holder of one of its names pass, and nobody else."""
    scenario = (
        Scenario()
        .with_role("reader", permissions=list(held))
        .with_user(name="reader", email="reader@example.com", roles=["reader"])
    )
    reader = (await scenario.build(session=session, admin_user=admin_user)).users["reader"]
    check = has_any_permission("a:read", "b:read").dependency

    with nullcontext() if passes else pytest.raises(AccessDeniedError):
        await check(reader, session)


async def test_any_of_several_permissions_is_asked_of_the_replaced_class(
    session: KwikAsyncSession, admin_user: User, replaced_crud_users: type[_ReplacedCRUDUsers]
) -> None:
    """`has_any_permission` asks the replaced `has_permissions` for one name after the other."""
    with pytest.raises(AccessDeniedError):
        await has_any_permission("a:read", "b:read").dependency(admin_user, session)

    assert replaced_crud_users.asked == [("a:read",), ("b:read",)]


async def test_replaced_crud_users_class_is_honoured_by_the_escalation_guard(
    session: KwikAsyncSession,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    replaced_crud_users: type[_ReplacedCRUDUsers],
) -> None:
    """`forbid_privilege_escalation` lists the target's permissions and checks them through the replaced class."""
    context = Context(session=session, user=regular_user)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, settings=settings, context=context, target=admin_user)

    # The target's permissions decide, those of the active roles too, and the caller's are read for the line in the log.
    assert replaced_crud_users.listed == [admin_user.id, regular_user.id]
    assert replaced_crud_users.asked == [tuple(sorted(Permissions))]


async def test_escalation_guard_refuses_a_less_privileged_actor(
    session: KwikAsyncSession, settings: BaseKwikSettings, admin_user: User, regular_user: User
) -> None:
    """Acting on a more privileged account, or handing out a permission one lacks, is refused; oneself is not."""
    context = Context(session=session, user=regular_user)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, settings=settings, context=context, target=admin_user)
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(
            actor=regular_user, settings=settings, context=context, permissions=[REQUIRED]
        )
    await forbid_privilege_escalation(actor=regular_user, settings=settings, context=context, target=regular_user)
    await forbid_privilege_escalation(actor=admin_user, settings=settings, context=context, target=regular_user)


async def test_escalation_guard_logs_each_refusal(
    session: KwikAsyncSession,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    loguru_messages: list[str],
) -> None:
    """A refusal writes one line with the ids of both accounts and what is missing, and no email; a pass writes none."""
    context = Context(session=session, user=regular_user)
    await forbid_privilege_escalation(actor=admin_user, settings=settings, context=context, target=regular_user)
    assert loguru_messages == []

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, settings=settings, context=context, target=admin_user)
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(
            actor=regular_user, settings=settings, context=context, permissions=[REQUIRED]
        )

    on_account, on_permissions = loguru_messages
    assert f"refused user {regular_user.id} an action on user {admin_user.id}: missing permissions" in on_account
    assert all(f"'{permission}'" in on_account for permission in Permissions)
    assert admin_user.email not in on_account
    assert f"an action on permissions: missing permissions ['{REQUIRED}']" in on_permissions


async def test_replaced_crud_users_class_can_only_add_to_what_protects_an_account(  # noqa: PLR0913, PLR0917
    session: KwikAsyncSession,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    permission_factory: PermissionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What `get_permissions` adds to the roles protects the account; what it leaves out of an active role does too."""
    listed: dict[int, list[Permission]] = {
        admin_user.id: [],
        regular_user.id: [await permission_factory(name="kwik-test-added")],
    }

    async def replaced(*, user: User, context: object) -> list[Permission]:  # noqa: ARG001
        return listed[user.id]

    monkeypatch.setattr(crud_users, "get_permissions", replaced)
    context = Context(session=session, user=regular_user)

    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=regular_user, settings=settings, context=context, target=admin_user)
    with pytest.raises(AccessDeniedError):
        await forbid_privilege_escalation(actor=admin_user, settings=settings, context=context, target=regular_user)


async def test_escalation_guard_can_be_switched_off(
    session: KwikAsyncSession, settings: BaseKwikSettings, admin_user: User, regular_user: User
) -> None:
    """With the guard switched off, nothing is checked."""
    relaxed = settings.model_copy(update={"PRIVILEGE_ESCALATION_GUARD": False})
    context = Context(session=session, user=regular_user)

    await forbid_privilege_escalation(actor=regular_user, settings=relaxed, context=context, target=admin_user)
