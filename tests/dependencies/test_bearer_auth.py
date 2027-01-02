"""Bearer-token authentication through HTTPBearer, with the per-request auth-session check."""

import hashlib
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock

import jwt
import pytest
from fastapi import APIRouter, Depends
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.orm import selectinload

from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, issue_session, open_session, revoke_session
from kwik.core.enum import Permissions
from kwik.crud import Context, CRUDUsers, crud_permissions, crud_roles, crud_users
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves annotations at runtime
    current_token,
    current_user,
    resolved_user,
)
from kwik.dependencies.permissions import has_permission
from kwik.dependencies.token import _get_auth_session_store
from kwik.exceptions import AccessDeniedError
from kwik.exceptions.auth import InvalidBearerTokenError
from kwik.models import RolePermission, UserRole
from kwik.routers import ApiKeyRouter, AuthenticatedRouter
from kwik.schemas import PermissionDefinition, RoleDefinition
from kwik.security import (
    ALGORITHM,
    authenticate_from_payload,
    authenticate_from_token,
    create_token,
    decode_token,
)
from kwik.testing import using
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from tests.app_models import ApiKey, Role, User
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from httpx2 import Response
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlalchemy.sql.dml import UpdateBase

    from kwik.crud import MaybeUserCtx
    from kwik.database import KwikAsyncSession
    from kwik.schemas import Token, TokenPayload
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory
    from tests.shared import ReplaceCRUDUsers

    type Sessions = async_sessionmaker[KwikAsyncSession]

READ = "shelf:read"
PROBE_PATH = "/probe"
ME_PATH = "/probe/me"
ADMIN_PATH = "/admin-only"
KEYED_PATH = "/keyed"
CHALLENGE = "Bearer"
INVALID_TOKEN_CHALLENGE = 'Bearer error="invalid_token"'
EXPIRED_AGO = timedelta(minutes=1)
GHOST_SESSION_ID = "ghost"
INACTIVE_DETAIL = "Inactive user"
MISSING_USER_ID = 2_000_000_000
OTHER_PASSWORD_HASH = "the hash of another password"
ACCOUNT_STATEMENTS = 1
KEY_PREFIX = "kwk_"
KEY_BYTES = 48
SUFFIX_LENGTH = 4


def _router() -> APIRouter:
    """Build a router with a bearer-only route, a has_permission route and an API-key route."""
    router = APIRouter()

    probe = AuthenticatedRouter(prefix=PROBE_PATH)

    @probe.get("")
    async def probe_route(token: current_token) -> dict[str, int | None]:
        return {"sub": token.sub}

    @probe.get("/me")
    async def me_route(user: current_user) -> dict[str, int]:
        return {"id": user.id}

    @router.get(ADMIN_PATH, dependencies=[has_permission(Permissions.impersonification)])
    async def admin_route() -> dict[str, bool]:
        return {"ok": True}

    keyed = ApiKeyRouter(prefix=KEYED_PATH)

    @keyed.get("", dependencies=[has_permission(Permissions.impersonification)])
    async def keyed_route() -> dict[str, bool]:
        return {"ok": True}

    router.include_router(probe)
    router.include_router(keyed)
    return router


def _bearer(token: str) -> dict[str, str]:
    """Return an Authorization header carrying ``token``."""
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _client(kwik: Kwik, session: KwikAsyncSession) -> AsyncGenerator[KwikClient]:
    """Run the application, its sessions on the connection of ``session``, and yield a client for it."""
    async with running(kwik.app), bind_app_sessions(kwik.app, session), KwikClient(kwik.app) as client:
        yield client


@pytest.fixture
def store() -> InMemoryAuthSessionStore:
    """Return an empty in-memory session store."""
    return InMemoryAuthSessionStore()


@pytest.fixture
async def legacy_client(settings: BaseKwikSettings, session: KwikAsyncSession) -> AsyncGenerator[KwikClient]:
    """Client for an application without a session store (kwik 1.13 behaviour)."""
    async with _client(Kwik(settings=settings, api_router=_router()), session) as client:
        yield client


@pytest.fixture
async def session_client(
    settings: BaseKwikSettings, session: KwikAsyncSession, store: InMemoryAuthSessionStore
) -> AsyncGenerator[KwikClient]:
    """Client for an application configured with an in-memory session store."""
    kwik = Kwik(settings=settings, api_router=_router(), auth_session_store=store)
    async with _client(kwik, session) as client:
        yield client


async def test_missing_header_is_401_with_challenge(legacy_client: KwikClient, settings: BaseKwikSettings) -> None:
    """A request without an Authorization header gets 401 and the bare Bearer challenge."""
    response = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == CHALLENGE


async def test_non_bearer_scheme_is_401(legacy_client: KwikClient, settings: BaseKwikSettings) -> None:
    """A non-Bearer Authorization scheme counts as a missing token."""
    response = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers={"Authorization": "Basic xxx"})
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == CHALLENGE


async def test_expired_token_is_401_invalid_token(
    legacy_client: KwikClient, settings: BaseKwikSettings, admin_user: User
) -> None:
    """An expired token gets 401 with the invalid_token challenge."""
    expired = jwt.encode(
        {"exp": datetime.now(UTC) - EXPIRED_AGO, "sub": str(admin_user.id), "kwik_impersonate": ""},
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )
    response = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(expired))
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_bearer_rejects_refresh_token(
    session_client: KwikClient, settings: BaseKwikSettings, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """A refresh token is not accepted as a bearer token."""
    token = await open_session(user_id=admin_user.id, settings=settings, store=store)
    assert token.refresh_token is not None
    response = await session_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(token.refresh_token))
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_legacy_token_accepted_without_store(
    legacy_client: KwikClient, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Without a store, a token without a session id authenticates as in kwik 1.13."""
    token = create_token(user_id=admin_user.id, settings=settings)
    response = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(token.access_token))
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"sub": admin_user.id}


async def test_no_store_ignores_sid(legacy_client: KwikClient, settings: BaseKwikSettings, admin_user: User) -> None:
    """Without a store, the session id claim is not checked."""
    token = create_token(user_id=admin_user.id, session_id=GHOST_SESSION_ID, settings=settings)
    response = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(token.access_token))
    assert response.status_code == HTTPStatus.OK


async def test_store_rejects_token_without_sid(
    session_client: KwikClient, settings: BaseKwikSettings, admin_user: User
) -> None:
    """With a store, a token without a session id is refused."""
    token = create_token(user_id=admin_user.id, settings=settings)
    response = await session_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(token.access_token))
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_store_accepts_open_session(
    session_client: KwikClient, settings: BaseKwikSettings, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """With a store, an access token of an open session authenticates."""
    token = await open_session(user_id=admin_user.id, settings=settings, store=store)
    response = await session_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=_bearer(token.access_token))
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"sub": admin_user.id}


async def test_revoked_session_is_401_on_next_request(
    session_client: KwikClient, store: InMemoryAuthSessionStore, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Revoking a session refuses its access token on the very next request."""
    url = f"{settings.API_V1_STR}{PROBE_PATH}"
    token = await open_session(user_id=admin_user.id, settings=settings, store=store)
    assert (await session_client.get(url, headers=_bearer(token.access_token))).status_code == HTTPStatus.OK
    session_id = decode_token(token=token.access_token, settings=settings).sid
    assert session_id is not None
    await revoke_session(session_id=session_id, store=store)
    assert (await session_client.get(url, headers=_bearer(token.access_token))).status_code == HTTPStatus.UNAUTHORIZED


async def test_has_permission_path_checks_session(
    session_client: KwikClient, store: InMemoryAuthSessionStore, settings: BaseKwikSettings, admin_user: User
) -> None:
    """A has_permission route refuses a revoked session with 401, not 403."""
    url = f"{settings.API_V1_STR}{ADMIN_PATH}"
    token = await open_session(user_id=admin_user.id, settings=settings, store=store)
    assert (await session_client.get(url, headers=_bearer(token.access_token))).status_code == HTTPStatus.OK
    session_id = decode_token(token=token.access_token, settings=settings).sid
    assert session_id is not None
    await revoke_session(session_id=session_id, store=store)
    response = await session_client.get(url, headers=_bearer(token.access_token))
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_has_permission_path_missing_token_is_401(session_client: KwikClient, settings: BaseKwikSettings) -> None:
    """A has_permission route without any credential gets 401 and the Bearer challenge."""
    response = await session_client.get(f"{settings.API_V1_STR}{ADMIN_PATH}")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == CHALLENGE


async def test_api_key_path_unchanged(
    session_client: KwikClient, settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """An API key authenticates a has_permission route with a store configured and no bearer token."""
    plaintext = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    session.add(
        ApiKey(
            user_id=admin_user.id,
            name="Bearer test key",
            prefix=KEY_PREFIX,
            key_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
            key_suffix=plaintext[-SUFFIX_LENGTH:],
        )
    )
    await session.flush()
    response = await session_client.get(f"{settings.API_V1_STR}{KEYED_PATH}", headers={"X-API-Key": plaintext})
    assert response.status_code == HTTPStatus.OK


def test_openapi_declares_http_bearer_only(settings: BaseKwikSettings) -> None:
    """The OpenAPI document declares one HTTP bearer scheme and no OAuth2 password flow."""
    schemes = Kwik(settings=settings, api_router=_router()).app.openapi()["components"]["securitySchemes"]
    assert schemes == {"bearer": {"type": "http", "scheme": "bearer"}}


async def test_store_override_is_honoured(
    settings: BaseKwikSettings, session: KwikAsyncSession, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """An application can supply its store by overriding the store dependency."""
    kwik = Kwik(settings=settings, api_router=_router())

    async def overriding_store() -> InMemoryAuthSessionStore:
        return store

    kwik.app.dependency_overrides[_get_auth_session_store] = overriding_store
    url = f"{settings.API_V1_STR}{PROBE_PATH}"
    without_sid = create_token(user_id=admin_user.id, settings=settings)
    with_session = await open_session(user_id=admin_user.id, settings=settings, store=store)
    async with _client(kwik, session) as client:
        assert (await client.get(url, headers=_bearer(without_sid.access_token))).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.get(url, headers=_bearer(with_session.access_token))).status_code == HTTPStatus.OK


async def test_authenticate_from_token_checks_store(
    settings: BaseKwikSettings, session: KwikAsyncSession, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """authenticate_from_token refuses a dead session and returns the user of a live one."""
    live = await open_session(user_id=admin_user.id, settings=settings, store=store)
    dead = await open_session(user_id=admin_user.id, settings=settings, store=store)
    dead_session_id = decode_token(token=dead.access_token, settings=settings).sid
    assert dead_session_id is not None
    await revoke_session(session_id=dead_session_id, store=store)

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_token(token=dead.access_token, settings=settings, session=session, store=store)
    user = await authenticate_from_token(token=live.access_token, settings=settings, session=session, store=store)
    assert user.id == admin_user.id


async def _deactivate(session: KwikAsyncSession, user: User) -> None:
    """Mark ``user`` inactive inside ``session``; the change is rolled back at teardown."""
    row = await session.get(User, user.id)
    assert row is not None
    row.is_active = False
    await session.flush()


def _assert_inactive_refusal(response: Response) -> None:
    """Assert ``response`` is the 401 an inactive acting account gets."""
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["detail"] == INACTIVE_DETAIL
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_inactive_user_is_401_on_current_user_and_has_permission_routes(
    legacy_client: KwikClient, settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """An inactive account is refused on current_user and has_permission routes, even without a store."""
    headers = _bearer(create_token(user_id=admin_user.id, settings=settings).access_token)
    me_url = f"{settings.API_V1_STR}{ME_PATH}"
    admin_url = f"{settings.API_V1_STR}{ADMIN_PATH}"
    assert (await legacy_client.get(me_url, headers=headers)).status_code == HTTPStatus.OK
    assert (await legacy_client.get(admin_url, headers=headers)).status_code == HTTPStatus.OK

    await _deactivate(session, admin_user)

    _assert_inactive_refusal(await legacy_client.get(me_url, headers=headers))
    _assert_inactive_refusal(await legacy_client.get(admin_url, headers=headers))


async def test_inactive_impersonator_is_401(
    legacy_client: KwikClient,
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    regular_user: User,
) -> None:
    """Under impersonation the impersonator is the acting account and must be active."""
    token = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=settings)
    headers = _bearer(token.access_token)
    await _deactivate(session, admin_user)

    _assert_inactive_refusal(await legacy_client.get(f"{settings.API_V1_STR}{ME_PATH}", headers=headers))
    _assert_inactive_refusal(await legacy_client.get(f"{settings.API_V1_STR}{ADMIN_PATH}", headers=headers))


async def test_missing_impersonator_is_401(
    legacy_client: KwikClient, settings: BaseKwikSettings, regular_user: User
) -> None:
    """An impersonation token whose impersonator no longer exists is refused."""
    token = create_token(user_id=regular_user.id, impersonator_user_id=MISSING_USER_ID, settings=settings)
    headers = _bearer(token.access_token)

    _assert_inactive_refusal(await legacy_client.get(f"{settings.API_V1_STR}{ME_PATH}", headers=headers))
    _assert_inactive_refusal(await legacy_client.get(f"{settings.API_V1_STR}{ADMIN_PATH}", headers=headers))


async def test_authenticated_router_refuses_an_inactive_account_on_every_route(
    legacy_client: KwikClient, settings: BaseKwikSettings, session: KwikAsyncSession, regular_user: User
) -> None:
    """A route of an AuthenticatedRouter that asks only for the token refuses a deactivated account too."""
    headers = _bearer(create_token(user_id=regular_user.id, settings=settings).access_token)
    url = f"{settings.API_V1_STR}{PROBE_PATH}"
    assert (await legacy_client.get(url, headers=headers)).status_code == HTTPStatus.OK

    await _deactivate(session, regular_user)

    _assert_inactive_refusal(await legacy_client.get(url, headers=headers))


async def test_authenticated_router_refuses_a_deleted_account_on_every_route(
    legacy_client: KwikClient, settings: BaseKwikSettings
) -> None:
    """A route that asks only for the token gives the token of an account that is gone the answer of any other."""
    headers = _bearer(create_token(user_id=MISSING_USER_ID, settings=settings).access_token)

    token_only = await legacy_client.get(f"{settings.API_V1_STR}{PROBE_PATH}", headers=headers)
    me = await legacy_client.get(f"{settings.API_V1_STR}{ME_PATH}", headers=headers)

    assert token_only.status_code == me.status_code == HTTPStatus.FORBIDDEN
    assert token_only.json() == me.json()


async def test_authenticated_router_refuses_a_token_from_before_a_password_change_on_every_route(
    legacy_client: KwikClient, settings: BaseKwikSettings, session: KwikAsyncSession, regular_user: User
) -> None:
    """Without a store, a token that carries the fingerprint of an old password is refused on a token-only route too."""
    token = create_token(user_id=regular_user.id, password_hash=regular_user.hashed_password, settings=settings)
    url = f"{settings.API_V1_STR}{PROBE_PATH}"
    assert (await legacy_client.get(url, headers=_bearer(token.access_token))).status_code == HTTPStatus.OK

    row = await session.get(User, regular_user.id)
    assert row is not None
    row.hashed_password = OTHER_PASSWORD_HASH
    await session.flush()
    response = await legacy_client.get(url, headers=_bearer(token.access_token))

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


@pytest.mark.parametrize("path", [PROBE_PATH, ME_PATH])
async def test_authenticated_router_reads_the_account_once(
    legacy_client: KwikClient,
    settings: BaseKwikSettings,
    admin_user: User,
    count_statements: Callable[[], int],
    path: str,
) -> None:
    """Whether a route asks for the user or not, authentication reads the account and nothing else."""
    headers = _bearer(create_token(user_id=admin_user.id, settings=settings).access_token)
    before = count_statements()

    response = await legacy_client.get(f"{settings.API_V1_STR}{path}", headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert count_statements() - before == ACCOUNT_STATEMENTS


async def test_impersonation_needs_the_permission_on_every_request(
    legacy_client: KwikClient, settings: BaseKwikSettings, admin_user: User, regular_user: User
) -> None:
    """The token of an impersonator who holds the permission is accepted; without the permission it is refused."""
    url = f"{settings.API_V1_STR}{ME_PATH}"
    allowed = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=settings)
    refused = create_token(user_id=admin_user.id, impersonator_user_id=regular_user.id, settings=settings)

    assert (await legacy_client.get(url, headers=_bearer(allowed.access_token))).status_code == HTTPStatus.OK
    response = await legacy_client.get(url, headers=_bearer(refused.access_token))

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE


async def test_authenticate_from_token_refuses_an_impersonator_without_the_permission(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User, regular_user: User
) -> None:
    """authenticate_from_token applies the rule of the bearer dependencies."""
    token = create_token(user_id=admin_user.id, impersonator_user_id=regular_user.id, settings=settings)

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_token(token=token.access_token, settings=settings, session=session)


async def test_impersonating_an_inactive_user_works(
    legacy_client: KwikClient,
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    regular_user: User,
) -> None:
    """An active impersonator may act as an inactive account."""
    token = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=settings)
    headers = _bearer(token.access_token)
    await _deactivate(session, regular_user)

    response = await legacy_client.get(f"{settings.API_V1_STR}{ME_PATH}", headers=headers)
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"id": regular_user.id}
    # Authenticated as the regular user, who lacks the permission: 403, not 401.
    assert (await legacy_client.get(f"{settings.API_V1_STR}{ADMIN_PATH}", headers=headers)).status_code == (
        HTTPStatus.FORBIDDEN
    )


async def test_authenticate_from_token_refuses_inactive(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """authenticate_from_token refuses an inactive account."""
    token = create_token(user_id=admin_user.id, settings=settings)
    await _deactivate(session, admin_user)

    with pytest.raises(InvalidBearerTokenError) as excinfo:
        await authenticate_from_token(token=token.access_token, settings=settings, session=session)
    assert excinfo.value.detail == INACTIVE_DETAIL


async def _add_api_key(session: KwikAsyncSession, user: User) -> str:
    """Add an API key of ``user`` to ``session`` and return its plaintext."""
    plaintext = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    session.add(
        ApiKey(
            user_id=user.id,
            name="A key",
            prefix=KEY_PREFIX,
            key_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
            key_suffix=plaintext[-SUFFIX_LENGTH:],
        )
    )
    await session.flush()
    return plaintext


def _payload_of(token: Token, settings: BaseKwikSettings) -> TokenPayload:
    """Return the payload of an access token, as a stream keeps it that was opened with the token."""
    return decode_token(token=token.access_token, settings=settings)


async def test_a_payload_is_checked_after_its_token_has_expired(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """A stream outlives the access token that it was opened with, so the expiry of the token does not count."""
    token = create_token(user_id=admin_user.id, settings=settings)
    payload = _payload_of(token, settings).model_copy(update={"exp": 1})

    user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)

    assert user.id == admin_user.id


async def test_a_payload_is_refused_after_its_session_has_ended(
    settings: BaseKwikSettings, session: KwikAsyncSession, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """The store is asked each time."""
    issued = await issue_session(user_id=admin_user.id, settings=settings, store=store)
    payload = _payload_of(issued.token, settings)
    assert await authenticate_from_payload(payload=payload, settings=settings, session=session, store=store)

    await revoke_session(session_id=issued.record.id, store=store)

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=store)


async def test_a_payload_without_a_session_is_refused_where_there_are_sessions(
    settings: BaseKwikSettings, session: KwikAsyncSession, store: InMemoryAuthSessionStore, admin_user: User
) -> None:
    """A payload that names no session cannot go past the store."""
    payload = _payload_of(create_token(user_id=admin_user.id, settings=settings), settings)

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=store)


@pytest.mark.parametrize("impersonated", [False, True])
@pytest.mark.parametrize("change", [{"is_active": False}, {"hashed_password": OTHER_PASSWORD_HASH}])
async def test_a_payload_is_checked_against_the_account_of_now(  # noqa: PLR0913
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    regular_user: User,
    change: dict[str, object],
    *,
    impersonated: bool,
) -> None:
    """What another transaction has changed counts, also when the session holds the acting account from before."""
    token = create_token(
        user_id=regular_user.id if impersonated else admin_user.id,
        impersonator_user_id=admin_user.id if impersonated else None,
        password_hash=admin_user.hashed_password,
        settings=settings,
    )
    payload = _payload_of(token, settings)
    assert await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
    held = await session.get(User, admin_user.id)

    # Past the objects of the session, as somebody else writes it.
    await session.execute(update(User.__table__).where(User.__table__.c.id == admin_user.id).values(change))

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
    assert held in session


@pytest.mark.parametrize("change", [{"is_active": False}, {"hashed_password": OTHER_PASSWORD_HASH}])
async def test_a_change_that_is_not_flushed_yet_counts_and_is_kept(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User, change: dict[str, object]
) -> None:
    """What the caller has set on the account that the session holds is written, and not read over."""
    held = await session.get(User, admin_user.id)
    token = create_token(user_id=held.id, password_hash=held.hashed_password, settings=settings)
    ((name, value),) = change.items()
    setattr(held, name, value)

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_token(token=token.access_token, settings=settings, session=session)

    assert getattr(held, name) == value
    column = User.__table__.c[name]
    assert await session.scalar(select(column).where(User.__table__.c.id == admin_user.id)) == value


async def test_whoever_checks_a_payload_says_whether_there_are_sessions(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """Without the store a revoked session would pass, so it cannot be left out by mistake."""
    payload = _payload_of(create_token(user_id=admin_user.id, settings=settings), settings)

    with pytest.raises(TypeError, match="store"):
        await authenticate_from_payload(payload=payload, settings=settings, session=session)


async def test_a_payload_of_a_user_who_is_gone_is_refused(
    settings: BaseKwikSettings, session: KwikAsyncSession, user_factory: UserFactory
) -> None:
    """The session holds the user, whose row somebody else has deleted."""
    user = await user_factory()
    payload = _payload_of(create_token(user_id=user.id, settings=settings), settings)
    held = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
    assert held.id == user.id

    await session.execute(delete(User.__table__).where(User.__table__.c.id == user.id))

    with pytest.raises(AccessDeniedError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)


async def test_a_payload_is_refused_when_the_impersonator_loses_the_permission(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User, regular_user: User
) -> None:
    """An impersonation ends with the right to it, also on a connection that is open."""
    token = create_token(user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=settings)
    payload = _payload_of(token, settings)
    assert await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)

    await session.execute(delete(UserRole.__table__).where(UserRole.__table__.c.user_id == admin_user.id))

    with pytest.raises(InvalidBearerTokenError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)


class UsersByTheirRoles(CRUDUsers[User]):
    """The rule of an application that goes by what the options have loaded."""

    select_options = (selectinload(User.roles).selectinload(Role.permissions),)

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
        """Return what the active roles grant, as the objects say."""
        return frozenset(each.name for role in user.roles if role.is_active for each in role.permissions)


@pytest.fixture
def sessions(concurrent_client: KwikClient) -> Sessions:
    """Return the factory of sessions on a database of the test, each with a connection of its own."""
    return concurrent_client.app.state.SessionLocal


@pytest.fixture
async def readers(sessions: Sessions, admin_user: User, regular_user: User) -> int:
    """Return the id of a role that gives the two users the right to read."""
    async with sessions.begin() as session:
        context = Context(session=session, user=admin_user)
        role = await crud_roles.create(obj_in=RoleDefinition(name="readers", is_active=True), context=context)
        permission = await crud_permissions.create(obj_in=PermissionDefinition(name=READ), context=context)
        await crud_roles.assign_permission(role=role, permission=permission, context=context)
        for user in (admin_user, regular_user):
            await crud_roles.assign_user(role=role, user=user, context=context)
        return role.id


# What takes the right from the user, by the id of the role and that of the user.
TAKES_THE_RIGHT: dict[str, Callable[[int, int], UpdateBase]] = {
    "the permission from the role": lambda role_id, _: delete(RolePermission).where(RolePermission.role_id == role_id),
    "the role from everybody": lambda role_id, _: update(Role).where(Role.id == role_id).values(is_active=False),
    "the user from the role": lambda role_id, user_id: delete(UserRole).where(
        UserRole.role_id == role_id, UserRole.user_id == user_id
    ),
}


@pytest.mark.parametrize("taken", TAKES_THE_RIGHT)
async def test_a_second_check_in_one_session_sees_what_was_taken(  # noqa: PLR0913, PLR0917 - fixtures
    settings: BaseKwikSettings,
    sessions: Sessions,
    readers: int,
    regular_user: User,
    replace_crud_users: ReplaceCRUDUsers,
    taken: str,
) -> None:
    """A rule that reads what the options have loaded goes by what somebody else has committed since."""
    replace_crud_users(UsersByTheirRoles)
    payload = _payload_of(create_token(user_id=regular_user.id, settings=settings), settings)

    async with sessions() as session:
        context = Context(session=session, user=None)
        user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
        assert await crud_users.has_permissions(user=user, permissions=[READ], context=context)

        async with sessions.begin() as other:
            await other.execute(TAKES_THE_RIGHT[taken](readers, regular_user.id))

        again = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
        assert again is user
        assert not await crud_users.has_permissions(user=again, permissions=[READ], context=context)


@pytest.mark.parametrize("held", ["by itself", "through another user"])
@pytest.mark.parametrize("taken", ["the permission from the role", "the role from everybody"])
async def test_a_first_check_sees_what_was_taken_from_a_role_that_the_session_holds(  # noqa: PLR0913, PLR0917 - fixtures
    settings: BaseKwikSettings,
    sessions: Sessions,
    readers: int,
    admin_user: User,
    regular_user: User,
    replace_crud_users: ReplaceCRUDUsers,
    taken: str,
    held: str,
) -> None:
    """The session does not know the account yet, and has read its role before the right was taken."""
    replace_crud_users(UsersByTheirRoles)
    payload = _payload_of(create_token(user_id=regular_user.id, settings=settings), settings)

    async with sessions() as session:
        context = Context(session=session, user=None)
        if held == "by itself":
            role = await session.get_one(Role, readers, options=[selectinload(Role.permissions)])
        else:
            somebody_else = await crud_users.get_if_exist(entity_id=admin_user.id, context=context)
            (role,) = [each for each in somebody_else.roles if each.id == readers]
        assert [each.name for each in role.permissions] == [READ]

        async with sessions.begin() as other:
            await other.execute(TAKES_THE_RIGHT[taken](readers, regular_user.id))

        user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
        assert role in user.roles
        assert not await crud_users.has_permissions(user=user, permissions=[READ], context=context)


class UsersWhoseRolesLoadTheirRights(CRUDUsers[User]):
    """A rule whose options name the roles alone, and which loads the permissions of a role that has none loaded."""

    select_options = (selectinload(User.roles),)

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        """Return what the roles grant."""
        for role in user.roles:
            if "permissions" in inspect(role).unloaded:
                await context.session.refresh(role, ["permissions"])
        return frozenset(each.name for role in user.roles for each in role.permissions)


@pytest.mark.parametrize("check", ["first", "second"])
async def test_a_rule_that_loads_what_the_options_do_not_name_sees_what_was_taken(  # noqa: PLR0913, PLR0917 - fixtures
    settings: BaseKwikSettings,
    sessions: Sessions,
    readers: int,
    regular_user: User,
    replace_crud_users: ReplaceCRUDUsers,
    check: str,
) -> None:
    """The check unloads it from the roles that it reads again, so the rule does not find the permissions of before."""
    replace_crud_users(UsersWhoseRolesLoadTheirRights)
    payload = _payload_of(create_token(user_id=regular_user.id, settings=settings), settings)

    async with sessions() as session:
        context = Context(session=session, user=None)
        if check == "first":
            role = await session.get_one(Role, readers, options=[selectinload(Role.permissions)])
        else:
            user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
            assert await crud_users.has_permissions(user=user, permissions=[READ], context=context)
            (role,) = user.roles
        assert [each.name for each in role.permissions] == [READ]

        async with sessions.begin() as other:
            await other.execute(delete(RolePermission).where(RolePermission.role_id == readers))

        user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
        assert user.roles == [role]
        assert not await crud_users.has_permissions(user=user, permissions=[READ], context=context)


async def test_an_id_that_no_account_can_have_is_refused(
    settings: BaseKwikSettings, session: KwikAsyncSession, regular_user: User, replace_crud_users: ReplaceCRUDUsers
) -> None:
    """The column cannot hold it, and the database has an error for it: nobody is asked, also with options."""
    replace_crud_users(UsersByTheirRoles)
    held = await session.get_one(User, regular_user.id)
    payload = _payload_of(create_token(user_id=2**70, settings=settings), settings)

    with pytest.raises(AccessDeniedError):
        await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
    assert held in session


@pytest.mark.parametrize(("users", "first", "second"), [(CRUDUsers, 1, 1), (UsersByTheirRoles, 2, 5)])
async def test_the_statements_of_a_check(  # noqa: PLR0913, PLR0917 - fixtures
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    regular_user: User,
    replace_crud_users: ReplaceCRUDUsers,
    count_statements: Callable[[], int],
    users: type[CRUDUsers],
    first: int,
    second: int,
) -> None:
    """With an empty session, as at the start of a request, it reads the account once, and the options are all else."""
    replace_crud_users(users)
    payload = _payload_of(create_token(user_id=regular_user.id, settings=settings), settings)
    session.expunge_all()
    sent = []

    for _ in range(2):
        before = count_statements()
        user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)
        assert user in session
        sent.append(count_statements() - before)

    assert sent == [first, second]


@pytest.mark.parametrize("mock", [Mock, MagicMock])
async def test_a_mock_in_the_place_of_the_users_is_asked_for_the_account_alone(
    settings: BaseKwikSettings, session: KwikAsyncSession, regular_user: User, mock: type[Mock]
) -> None:
    """What it has as its options is another mock, by which nothing is read."""
    payload = _payload_of(create_token(user_id=regular_user.id, settings=settings), settings)
    held = await session.get_one(User, regular_user.id)
    users = mock(spec=CRUDUsers)
    users.get.return_value = held

    with using(crud_users=users):
        user = await authenticate_from_payload(payload=payload, settings=settings, session=session, store=None)

    assert user is held
    users._all.assert_not_called()


@pytest.mark.parametrize(("router_class", "tokened"), [(AuthenticatedRouter, True), (ApiKeyRouter, False)])
async def test_the_dependencies_of_a_router_run_after_its_authentication(
    settings: BaseKwikSettings,
    session: KwikAsyncSession,
    admin_user: User,
    router_class: type[AuthenticatedRouter | ApiKeyRouter],
    *,
    tokened: bool,
) -> None:
    """They hold for every route of the router, in their order, and only for whoever has signed in."""
    ran: list[str] = []

    async def first() -> None:
        ran.append("first")

    async def second(user: resolved_user) -> None:
        ran.append(f"second for {user.id}")

    router = router_class(PROBE_PATH, dependencies=[Depends(first), Depends(second)], tags=["Probes"])

    @router.get("")
    async def probe() -> None:
        ran.append("the route")

    kwik = Kwik(settings=settings, api_router=router)
    if tokened:
        headers = _bearer(create_token(user_id=admin_user.id, settings=settings).access_token)
    else:
        headers = {"X-API-Key": await _add_api_key(session, admin_user)}
    async with _client(kwik, session) as client:
        url = f"{settings.API_V1_STR}{PROBE_PATH}"
        assert (await client.get(url)).status_code == HTTPStatus.UNAUTHORIZED
        assert ran == []
        assert (await client.get(url, headers=headers)).status_code == HTTPStatus.OK
    assert ran == ["first", f"second for {admin_user.id}", "the route"]
    assert [route.tags for route in router.routes] == [["Probes"]]
    assert router_class(PROBE_PATH).tags == [PROBE_PATH.strip("/")]


async def test_api_key_owner_rule_unchanged(
    session_client: KwikClient, settings: BaseKwikSettings, session: KwikAsyncSession, admin_user: User
) -> None:
    """The API-key path keeps its own inactive-owner answer."""
    plaintext = await _add_api_key(session, admin_user)
    await _deactivate(session, admin_user)

    response = await session_client.get(f"{settings.API_V1_STR}{KEYED_PATH}", headers={"X-API-Key": plaintext})
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["detail"] == "API key owner is inactive"
