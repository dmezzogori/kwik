"""Tests for the verify_api_key FastAPI dependency."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from fastapi import FastAPI, HTTPException, Request, status
from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import async_object_session
from sqlalchemy.orm import selectinload, with_loader_criteria

from kwik.crud import CRUDApiKeys, CRUDUsers
from kwik.database import KwikAsyncSession, set_audit_user
from kwik.dependencies.api_key import ApiKeyContext, verify_api_key
from kwik.dependencies.permissions import has_permission
from kwik.exceptions import AccessDeniedError, KwikError, kwik_exception_handler
from kwik.models.user import RolePermission, UserRole
from kwik.routers import ApiKeyRouter
from kwik.security import hash_password
from kwik.settings import BaseKwikSettings
from kwik.testing import using
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from tests.app_models import ApiKey, Permission, Role, User
from tests.models.models_for_audit import Line, Memo

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from fastapi.requests import HTTPConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import ORMExecuteState
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.models import ApiKeyColumns, UserColumns

KEY_PREFIX = "kwk_"
KEY_BYTES = 48
SUFFIX_LENGTH = 4
ONE_SECOND = timedelta(seconds=1)
READ_ONLY = 1
READ_AND_WRITE = 2
# One commit ends the reading of the key, one the noting of its use.
COMMITS_OF_A_USE = 2
REFUSAL = "This key is not for here"


def _make_key() -> tuple[str, str]:
    """Generate a plaintext key and its SHA-256 hash."""
    raw = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    key_hash = hashlib.sha256(raw.encode()).hexdigest()
    return raw, key_hash


async def _create_user(session: AsyncSession, *, is_active: bool = True, email: str = "test@example.com") -> User:
    """Create a test user."""
    user = User(
        name="Test",
        surname="User",
        email=email,
        hashed_password=await hash_password("password"),
        is_active=is_active,
    )
    session.add(user)
    await session.flush()
    return user


async def _create_api_key(  # noqa: PLR0913
    session: AsyncSession,
    user: User,
    plaintext: str,
    key_hash: str,
    *,
    expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
) -> ApiKey:
    """Create an API key row."""
    api_key = ApiKey(
        user_id=user.id,
        name="Test Key",
        prefix=KEY_PREFIX,
        key_hash=key_hash,
        key_suffix=plaintext[-SUFFIX_LENGTH:],
        expires_at=expires_at,
        revoked_at=revoked_at,
    )
    session.add(api_key)
    await session.flush()
    return api_key


@pytest.fixture
async def client(session: KwikAsyncSession) -> AsyncGenerator[KwikClient]:
    """Return a client of a FastAPI app with an ApiKeyRouter, its sessions on the connection of ``session``."""
    app = FastAPI()
    app.state.settings = BaseKwikSettings()
    app.exception_handler(KwikError)(kwik_exception_handler)

    router = ApiKeyRouter(prefix="/test")

    @router.get("/protected")
    async def protected_endpoint(context: ApiKeyContext) -> dict:
        return {"user_id": context.user.id}

    @router.get(
        "/with-permission",
        dependencies=(has_permission("monitoring_read"),),
    )
    async def permission_endpoint(context: ApiKeyContext) -> dict:
        return {"user_id": context.user.id}

    app.include_router(router)

    async with bind_app_sessions(app, session), KwikClient(app) as client:
        yield client


class TestVerifyApiKeyValid:
    """Valid API key returns 200 and updates last_used_at."""

    async def test_valid_key_returns_200(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """A valid, non-expired, non-revoked key for an active user returns 200."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["user_id"] == user.id

    async def test_valid_key_updates_last_used_at(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Successful auth updates last_used_at on the key."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)

        assert api_key.last_used_at is None

        await client.get("/test/protected", headers={"X-API-Key": plaintext})

        await session.refresh(api_key)
        assert api_key.last_used_at is not None

    async def test_statements_of_a_request(
        self, client: KwikClient, session: KwikAsyncSession, count_statements: Callable[[], int]
    ) -> None:
        """
        One reads the key with its user; the first request within a minute sends another, for the time of the use.

        To ask `crud_users.get` for the user sends none.
        """
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)
        statements = []

        for _ in range(2):
            before = count_statements()
            await client.get("/test/protected", headers={"X-API-Key": plaintext})
            statements.append(count_statements() - before)

        assert statements == [READ_AND_WRITE, READ_ONLY]

    async def test_a_key_that_is_loaded_already(self, session: KwikAsyncSession) -> None:
        """The write leaves it in the session with all its values, and with nothing to be written."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)
        await session.commit()

        await verify_api_key(request=Request({"type": "http"}), x_api_key=plaintext, session=session)

        state = inspect(api_key)
        assert state.persistent
        assert not state.modified
        assert not state.expired_attributes
        await session.refresh(api_key)
        assert api_key.last_used_at is not None


class TestTheUserOfAKey:
    """It is the one that `crud_users.get` finds, as the user of a bearer token is."""

    class Users(CRUDUsers):
        """It notes whom it was asked for."""

        def __init__(self) -> None:
            """Begin with nobody."""
            super().__init__()
            self.asked_for: list[int] = []

        async def get(
            self, *, entity_id: int, context: MaybeUserCtx, options: Sequence[ExecutableOption] | None = None
        ) -> UserColumns | None:
            """Note the id."""
            self.asked_for.append(entity_id)
            return await super().get(entity_id=entity_id, context=context, options=options)

    class UsersWithRoles(Users):
        """It loads the roles of each user."""

        select_options: ClassVar[tuple[ExecutableOption, ...]] = (selectinload(User.roles),)

    class ActiveUsers(Users):
        """It leaves a user out whose name says that they are gone."""

        select_options: ClassVar[tuple[ExecutableOption, ...]] = (with_loader_criteria(User, User.name != "Test"),)

    class KnownUsers(Users):
        """Its `get` hides the same user, and it has no options."""

        async def get(
            self, *, entity_id: int, context: MaybeUserCtx, options: Sequence[ExecutableOption] | None = None
        ) -> UserColumns | None:
            """Find nobody of this name."""
            user = await super().get(entity_id=entity_id, context=context, options=options)
            return None if user is None or user.name == "Test" else user

    async def _verified(self, session: KwikAsyncSession, users: Users) -> UserCtx:
        """Return the context of a request with a key, in a new session of the same connection."""
        plaintext, key_hash = _make_key()
        await _create_api_key(session, await _create_user(session), plaintext, key_hash)
        await session.commit()
        session.expunge_all()
        request = Request({"type": "http"})
        with using(crud_users=users):
            context = await verify_api_key(request=request, x_api_key=plaintext, session=session)
        assert request.state.api_key_user is context.user
        return context

    async def test_it_has_what_the_options_load(self, session: KwikAsyncSession) -> None:
        """It is read through `crud_users.get`, with the connection given back afterwards."""
        users = self.UsersWithRoles()

        context = await self._verified(session, users)

        assert users.asked_for == [context.user.id]
        assert context.user.roles == []
        assert not session.in_transaction()

    async def test_without_options_it_comes_with_the_key(self, session: KwikAsyncSession) -> None:
        """`get` is asked, and gives the user that the session has."""
        users = self.Users()

        context = await self._verified(session, users)

        assert users.asked_for == [context.user.id]
        assert "roles" in inspect(context.user).unloaded

    @pytest.mark.parametrize("users", [ActiveUsers, KnownUsers])
    async def test_a_user_whom_the_application_hides(self, session: KwikAsyncSession, users: type[Users]) -> None:
        """Nobody comes in with the key of somebody whom `get` does not find, by the options or by a rule in it."""
        with pytest.raises(HTTPException) as caught:
            await self._verified(session, users())

        assert caught.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert caught.value.detail == "API key owner is inactive"


class TestTheCheckOfTheApplication:
    """`check` of `crud_api_keys` sees each key that is valid, and refuses by raising."""

    class Keys(CRUDApiKeys):
        """It notes what it was asked about, and can refuse it."""

        def __init__(self, *, refuses: bool = False) -> None:
            """Begin with nothing."""
            super().__init__()
            self.refuses = refuses
            self.asked: list[tuple[ApiKeyColumns, HTTPConnection]] = []

        async def check(self, api_key: ApiKeyColumns, request: HTTPConnection) -> None:
            """Note both, and write into the row before a refusal."""
            self.asked.append((api_key, request))
            if self.refuses:
                api_key.name = REFUSAL
                session = async_object_session(api_key)
                assert session is not None
                await session.flush()
                raise AccessDeniedError(REFUSAL)

    class PlainFunction(CRUDApiKeys):
        """Its `check` is no coroutine function."""

        def check(self, api_key: ApiKeyColumns, request: HTTPConnection) -> None:  # type: ignore[override]
            """Let the key pass, if anybody came so far."""

    class Writes(CRUDApiKeys):
        """Its `check` writes a line, which has to keep who has written it, and can refuse the key then."""

        def __init__(self, *, refuses: bool = False) -> None:
            """Say whether it refuses."""
            super().__init__()
            self.refuses = refuses

        async def check(self, api_key: ApiKeyColumns, request: HTTPConnection) -> None:  # noqa: ARG002 - not needed
            """Add the line to the session of the request, and send it before a refusal."""
            session = async_object_session(api_key)
            assert session is not None
            session.add(Line())
            if self.refuses:
                await session.flush()
                raise AccessDeniedError(REFUSAL)

    class RaisesOnce(CRUDApiKeys):
        """Its `check` raises what it was given at the first request, and lets the key pass after that."""

        def __init__(self, error: Exception) -> None:
            """Keep the error."""
            super().__init__()
            self.errors = [error]

        async def check(self, api_key: ApiKeyColumns, request: HTTPConnection) -> None:  # noqa: ARG002 - not needed
            """Raise the error, if it was not raised yet."""
            if self.errors:
                raise self.errors.pop()

    async def _key(self, session: KwikAsyncSession, **given: Any) -> tuple[ApiKey, str]:  # noqa: ANN401
        """Make a user with a key, and commit both."""
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, await _create_user(session), plaintext, key_hash, **given)
        await session.commit()
        return api_key, plaintext

    async def test_it_is_asked_at_each_request(
        self, client: KwikClient, session: KwikAsyncSession, count_statements: Callable[[], int]
    ) -> None:
        """Once for each, also when the time of the use is not due, and with no statement more than without it."""
        api_key, plaintext = await self._key(session)
        keys = self.Keys()
        statements = []

        with using(crud_api_keys=keys):
            for _ in range(2):
                before = count_statements()
                response = await client.get("/test/protected", headers={"X-API-Key": plaintext})
                statements.append(count_statements() - before)
                assert response.status_code == status.HTTP_200_OK

        asked = [(key.id, key.user.id, request.url.path) for key, request in keys.asked]
        assert asked == [(api_key.id, api_key.user_id, "/test/protected")] * 2
        assert statements == [READ_AND_WRITE, READ_ONLY]

    async def test_what_it_raises_is_the_answer(
        self, client: KwikClient, session: KwikAsyncSession, count_statements: Callable[[], int]
    ) -> None:
        """The key does not count as used then, and what the check has written is rolled back."""
        api_key, plaintext = await self._key(session)
        before = count_statements()

        with using(crud_api_keys=self.Keys(refuses=True)):
            response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert (response.status_code, response.json()["detail"]) == (status.HTTP_403_FORBIDDEN, REFUSAL)
        # The one that reads the key, and the one with which the check has written: none for the time of the use.
        assert count_statements() - before == READ_AND_WRITE
        await session.refresh(api_key)
        assert (api_key.name, api_key.last_used_at) == ("Test Key", None)

    async def test_nothing_is_committed_before_it(self, session: KwikAsyncSession) -> None:
        """So a rollback takes back what it has written, and a key that it lets pass is committed twice as before."""
        api_key, plaintext = await self._key(session)
        commits: list[object] = []
        event.listen(session.sync_session, "after_commit", commits.append)
        request = Request({"type": "http"})

        with using(crud_api_keys=self.Keys(refuses=True)), pytest.raises(AccessDeniedError):
            await verify_api_key(request=request, x_api_key=plaintext, session=session)
        assert commits == []
        await session.rollback()
        await session.refresh(api_key)
        assert (api_key.name, api_key.last_used_at) == ("Test Key", None)
        await session.commit()
        commits.clear()

        keys = self.Keys()
        with using(crud_api_keys=keys):
            await verify_api_key(request=request, x_api_key=plaintext, session=session)
        assert keys.asked == [(api_key, request)]
        assert len(commits) == COMMITS_OF_A_USE

    @pytest.mark.parametrize("refused", ["unknown", "revoked", "expired", "of an inactive user"])
    async def test_it_is_not_asked_about_a_key_that_is_refused(
        self, client: KwikClient, session: KwikAsyncSession, refused: str
    ) -> None:
        """Every other test of the key comes first."""
        yesterday = datetime.now(UTC) - timedelta(days=1)
        given = {"revoked": {"revoked_at": yesterday}, "expired": {"expires_at": yesterday}}.get(refused, {})
        api_key, plaintext = await self._key(session, **given)
        if refused == "of an inactive user":
            (await session.get_one(User, api_key.user_id)).is_active = False
            await session.commit()
        keys = self.Keys()

        with using(crud_api_keys=keys):
            sent = KEY_PREFIX + "bogus" if refused == "unknown" else plaintext
            response = await client.get("/test/protected", headers={"X-API-Key": sent})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert keys.asked == []

    async def test_what_it_writes_has_the_owner_of_the_key(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Where the application records who writes: the line needs a creator."""
        client.app.state.settings = BaseKwikSettings(RECORD_AUDIT_USER=True)
        api_key, plaintext = await self._key(session)

        with using(crud_api_keys=self.Writes()):
            response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK
        assert (await session.scalars(select(Line.creator_user_id))).all() == [api_key.user_id]

    async def test_what_it_writes_for_a_refused_key_is_not_there(
        self, client: KwikClient, session: KwikAsyncSession
    ) -> None:
        """Also when the application records who writes."""
        client.app.state.settings = BaseKwikSettings(RECORD_AUDIT_USER=True)
        _, plaintext = await self._key(session)

        with using(crud_api_keys=self.Writes(refuses=True)):
            response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert (await session.scalars(select(Line.creator_user_id))).all() == []

    @pytest.mark.parametrize("named", [False, True], ids=["nobody", "somebody"])
    async def test_after_a_refusal_that_the_application_catches(
        self, session: KwikAsyncSession, *, named: bool
    ) -> None:
        """The session says who writes as before, and not the owner of the refused key."""
        _, plaintext = await self._key(session)
        before = (await _create_user(session, email="before@example.com")).id if named else None
        set_audit_user(session, before)
        app = FastAPI()
        app.state.settings = BaseKwikSettings(RECORD_AUDIT_USER=True)
        request = Request({"type": "http", "app": app})

        with using(crud_api_keys=self.Writes(refuses=True)), pytest.raises(AccessDeniedError):
            await verify_api_key(request=request, x_api_key=plaintext, session=session)
        memo = Memo()
        session.add(memo)
        await session.flush()

        assert memo.creator_user_id == before

    async def test_in_a_transaction_of_the_caller(self, session: KwikAsyncSession) -> None:
        """Nothing is committed then: what `check` writes is committed or rolled back by the caller."""
        _, plaintext = await self._key(session)
        commits: list[object] = []
        event.listen(session.sync_session, "after_commit", commits.append)
        await session.execute(select(User.id))
        app = FastAPI()
        app.state.settings = BaseKwikSettings(RECORD_AUDIT_USER=True)

        with using(crud_api_keys=self.Writes()):
            await verify_api_key(request=Request({"type": "http", "app": app}), x_api_key=plaintext, session=session)

        assert commits == []
        await session.rollback()
        assert (await session.scalars(select(Line.creator_user_id))).all() == []

    @pytest.mark.parametrize(
        ("error", "answer"),
        [
            (HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, REFUSAL), status.HTTP_429_TOO_MANY_REQUESTS),
            (RuntimeError(REFUSAL), status.HTTP_500_INTERNAL_SERVER_ERROR),
        ],
        ids=["of HTTP", "any other"],
    )
    async def test_another_error_of_it(
        self, client: KwikClient, session: KwikAsyncSession, error: Exception, answer: int
    ) -> None:
        """An `HTTPException` is the answer, any other one that is no `KwikError` a 500; the key works afterwards."""
        _, plaintext = await self._key(session)
        headers = {"X-API-Key": plaintext}

        with using(crud_api_keys=self.RaisesOnce(error)):
            async with client.sibling(raise_server_exceptions=False) as lenient:
                refused = await lenient.get("/test/protected", headers=headers)
            accepted = await client.get("/test/protected", headers=headers)

        assert (refused.status_code, accepted.status_code) == (answer, status.HTTP_200_OK)

    async def test_a_plain_function_lets_nobody_in(self, session: KwikAsyncSession) -> None:
        """The first request fails, and the key does not count as used."""
        api_key, plaintext = await self._key(session)

        with using(crud_api_keys=self.PlainFunction()), pytest.raises(TypeError, match="await"):
            await verify_api_key(request=Request({"type": "http"}), x_api_key=plaintext, session=session)

        await session.refresh(api_key)
        assert api_key.last_used_at is None


class TestVerifyApiKeyRejection:
    """Invalid, expired, revoked keys and missing header return 401."""

    async def test_missing_header_returns_401(self, client: KwikClient) -> None:
        """Request without X-API-Key header returns 401."""
        response = await client.get("/test/protected")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_invalid_key_returns_401(self, client: KwikClient) -> None:
        """Non-existent key returns 401."""
        response = await client.get("/test/protected", headers={"X-API-Key": KEY_PREFIX + "bogus"})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_expired_key_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Expired key returns 401."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(
            session,
            user,
            plaintext,
            key_hash,
            expires_at=datetime.now(UTC) - timedelta(days=1),
        )

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_revoked_key_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Revoked key returns 401."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(
            session,
            user,
            plaintext,
            key_hash,
            revoked_at=datetime.now(UTC),
        )

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_inactive_user_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Key belonging to an inactive user returns 401."""
        user = await _create_user(session, is_active=False, email="inactive@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_user_that_is_not_loaded_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """An application that filters its users in every query, as for a soft delete, gets the key without its user."""

        def hide_inactive_users(state: ORMExecuteState) -> None:
            state.statement = state.statement.options(with_loader_criteria(User, User.is_active.is_(True)))

        user = await _create_user(session, is_active=False, email="inactive@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        event.listen(KwikAsyncSession.sync_session_class, "do_orm_execute", hide_inactive_users)
        try:
            response = await client.get("/test/protected", headers={"X-API-Key": plaintext})
        finally:
            event.remove(KwikAsyncSession.sync_session_class, "do_orm_execute", hide_inactive_users)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "API key owner is inactive"


class TestApiKeyTimezones:
    """API-key timestamps are stored and compared as timezone-aware UTC."""

    async def test_aware_expiry_one_second_past_is_refused(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """An aware expiry one second in the past is refused as expired."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash, expires_at=datetime.now(UTC) - ONE_SECOND)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "API key has expired"

    async def test_aware_expiry_one_second_ahead_is_accepted(
        self, client: KwikClient, session: KwikAsyncSession
    ) -> None:
        """An aware expiry in the near future is still valid."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash, expires_at=datetime.now(UTC) + timedelta(minutes=1))

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK

    async def test_last_used_at_is_aware_utc(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """After a call, last_used_at carries the UTC tzinfo."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)

        await client.get("/test/protected", headers={"X-API-Key": plaintext})

        await session.refresh(api_key)
        assert api_key.last_used_at is not None
        assert api_key.last_used_at.utcoffset() == timedelta(0)

    def test_columns_are_timezone_aware(self) -> None:
        """The three timestamp columns are timestamptz."""
        columns = ApiKey.__table__.c
        for name in ("expires_at", "revoked_at", "last_used_at"):
            assert columns[name].type.timezone is True


class TestHasPermissionWithApiKey:
    """has_permission works on ApiKeyRouter endpoints."""

    async def test_user_with_permission_passes(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """API key user with required permission gets 200."""
        user = await _create_user(session, email="perm@example.com")

        perm = Permission(name="monitoring_read", creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(perm)
        await session.flush()

        role = Role(name="test_role", is_active=True, creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(role)
        await session.flush()

        rp = RolePermission(
            role_id=role.id, permission_id=perm.id, creator_user_id=user.id, last_modifier_user_id=user.id
        )
        session.add(rp)
        ur = UserRole(user_id=user.id, role_id=role.id, creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(ur)
        await session.flush()

        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/with-permission", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK

    async def test_user_without_permission_gets_403(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """API key user without required permission gets 403."""
        user = await _create_user(session, email="noperm@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/with-permission", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_403_FORBIDDEN
