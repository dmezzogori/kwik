"""
Accounts without a password: how one comes to be, what it can do, and that a client takes it for any other.

Its users sign in by another way, or get a first password later. Until then every password is a wrong one, and neither
an answer nor the time that it takes says why.
"""

import re
import textwrap
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from fastapi import Request
from psycopg.errors import NotNullViolation
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

import kwik._security_core as security_core
import kwik.api.endpoints.users as users_endpoints
import kwik.auth.limiter as limiter_module
import kwik.crud.users as users_module
from kwik import Kwik
from kwik.api import build_api_router
from kwik.auth import CheckedAccount, InMemoryAuthSessionStore, InMemoryLoginLimiter, open_checked_session
from kwik.crud import Context, CRUDUsers, crud_api_keys, crud_users
from kwik.dependencies import verify_api_key
from kwik.exceptions import AuthenticationFailedError
from kwik.exceptions.base import TokenValidationError
from kwik.schemas import NewPassword, UserPasswordChange, UserRegistration
from kwik.security import (
    ALGORITHM,
    check_password,
    create_token,
    decode_token,
    generate_password_reset_token,
    hash_password,
    password_fingerprint,
    verify_password,
    verify_password_reset_token,
)
from tests.app_models import User
from tests.support import admin_headers_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx2
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from kwik.auth import PasswordReset, SignInEvent
    from kwik.crud import MaybeUserCtx, NoUserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory
    from tests.shared import ReplaceCRUDUsers

    type Guess = Callable[[str], Awaitable[httpx2.Response]]
    type Sessions = async_sessionmaker[KwikAsyncSession]

API = "/api/v1"
LOGIN = f"{API}/login"
USERS = f"{API}/users"
ME = f"{USERS}/me"

EMAIL = "ada@example.com"
OTHER_EMAIL = "grace@example.com"
NEW_EMAIL = "lovelace@example.com"
RIGHT = "the-right-password"
WRONG = "a-wrong-password"
NEW = "another-password"
# What the other service of `ByDirectory` takes.
OF_THE_DIRECTORY = "the-password-of-the-directory"
TOO_LONG = "x" * 73
NO_PASSWORD = "none"
REFUSALS = {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
FAILURES = 2
LATER = timedelta(minutes=5)
# The header that is another one for each answer.
HEADER_OF_EACH_ANSWER = "x-request-id"

PAGE = Path(__file__).parents[2] / "docs" / "handbook" / "docs" / "authentication.md"
REHASH = re.compile(r"\{#replaced-authenticate\}.*?```python\n(.*?)```", re.DOTALL)


class SignUp(UserRegistration):
    """A registration for which somebody may leave the password out."""

    password: NewPassword | None = None  # type: ignore[assignment]


class ByDirectory(CRUDUsers):
    """The users of an application that asks another service for the password."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Look at no hash."""
        user = await self.get_by_email(email=email, context=context)
        if user is None or password != OF_THE_DIRECTORY:
            raise AuthenticationFailedError
        return user


def rehash_of_the_page() -> Callable[[User, str, MaybeUserCtx], Awaitable[None]]:
    """Return the snippet of the handbook that writes a new hash at a login, as it is printed, in a function."""
    found = REHASH.search(PAGE.read_text("utf-8"))
    assert found is not None
    names: dict[str, Any] = {"User": User, "hash_password": hash_password, "update": update}
    code = "async def rehash(user, password, context):\n" + textwrap.indent(found[1], "    ")
    exec(compile(code, str(PAGE), "exec"), names)  # noqa: S102 - an example of kwik's own handbook
    return names["rehash"]


async def send_nothing(_reset: PasswordReset) -> None:
    """Stand for the function with which an application has the route for the page behind a link."""


def values_of(email: str = EMAIL) -> dict[str, object]:
    """Return the values of an account without a password."""
    return {"name": "Ada", "surname": "Lovelace", "email": email}


def bearer(token: str) -> dict[str, str]:
    """Return the header with the token."""
    return {"Authorization": f"Bearer {token}"}


def claims_of(token: str) -> dict[str, Any]:
    """Return what a token says."""
    return jwt.decode(token, options={"verify_signature": False})


@pytest.fixture
async def user(no_user_context: NoUserCtx) -> User:
    """Return an active account without a password."""
    return await crud_users.create_from_values(values=values_of(), context=no_user_context)


@pytest.fixture
async def other(user_factory: UserFactory) -> User:
    """Return an account with a password."""
    return await user_factory(name="grace", email=OTHER_EMAIL, password=RIGHT)


@pytest.fixture
def bcrypt_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the algorithm and the cost of each hash that bcrypt has compared a password with, which set its time."""
    checks: list[str] = []
    check = security_core.bcrypt.checkpw

    def noted(password: bytes, hashed: bytes) -> bool:
        result = check(password, hashed)
        checks.append(hashed.decode()[:7])
        return result

    monkeypatch.setattr(security_core.bcrypt, "checkpw", noted)
    return checks


@pytest.fixture
def events(client: KwikClient) -> list[SignInEvent]:
    """Return what the application is told."""
    told: list[SignInEvent] = []

    async def listen(event: SignInEvent, _session: AsyncSession) -> None:
        told.append(event)

    client.app.state.on_sign_in_event = listen
    return told


async def set_hash(session: AsyncSession, user: User, hashed_password: str | None) -> None:
    """Write a hash, or none, past the object."""
    await session.execute(
        update(User)
        .where(User.id == user.id)
        .values(hashed_password=hashed_password)
        .execution_options(synchronize_session=False)
    )


async def guess_at(route: str, client: KwikClient, user: User, admin: User) -> Guess:
    """Return what tries a password of `user` at one of the routes that check it."""
    own, of_admin = await admin_headers_for(client, user), await admin_headers_for(client, admin)
    user_id, email = user.id, user.email

    async def guess(password: str) -> httpx2.Response:
        if route == "login":
            return await client.post(f"{LOGIN}/access-token", data={"username": email, "password": password})
        if route == "email":
            return await client.put(ME, json={"email": NEW_EMAIL, "current_password": password}, headers=own)
        change = {"old_password": password, "new_password": NEW}
        if route == "own password":
            return await client.put(f"{ME}/password", json=change, headers=own)
        return await client.put(f"{USERS}/{user_id}/password", json=change, headers=of_admin)

    return guess


async def give_password(client: KwikClient, user: User, admin: User) -> None:
    """Let the administrator give the account a password."""
    response = await client.put(
        f"{USERS}/{user.id}/reset-password", json={"new_password": NEW}, headers=await admin_headers_for(client, admin)
    )
    assert response.status_code == HTTPStatus.OK, response.text


every_route = pytest.mark.parametrize("route", ["login", "own password", "password", "email"])


class TestCreation:
    """Where such an account comes from."""

    async def test_values_without_a_hash(self, user: User, session: KwikAsyncSession) -> None:
        """`create_from_values` needs none."""
        await session.refresh(user)
        assert user.hashed_password is None
        assert user.is_active

    @pytest.mark.parametrize("password", [None, RIGHT])
    async def test_a_registration_of_the_application(
        self, no_user_context: NoUserCtx, monkeypatch: pytest.MonkeyPatch, password: str | None
    ) -> None:
        """Its schema may let the password out. Then nothing is hashed."""
        hashed: list[str] = []

        async def noted(plain_password: str) -> str:
            hashed.append(plain_password)
            return await hash_password(plain_password)

        monkeypatch.setattr(users_module, "hash_password", noted)
        sign_up = SignUp.model_validate({**values_of(), "password": password})

        created = await crud_users.create(obj_in=sign_up, context=no_user_context)

        assert hashed == [each for each in (password,) if each is not None]
        assert (created.hashed_password is None) is (password is None)
        assert verify_password(RIGHT, created.hashed_password) is (password is not None)

    async def test_a_database_whose_column_takes_no_null(
        self, no_user_context: NoUserCtx, session: KwikAsyncSession, other: User
    ) -> None:
        """Before the migration the database says so, and everybody with a password goes on as before."""
        await session.execute(text("ALTER TABLE users ALTER COLUMN hashed_password SET NOT NULL"))

        with pytest.raises(IntegrityError) as refused:
            await crud_users.create_from_values(values=values_of(), context=no_user_context)

        assert isinstance(refused.value.orig, NotNullViolation)
        registration = UserRegistration.model_validate({**values_of(), "password": RIGHT})
        created = await crud_users.create(obj_in=registration, context=no_user_context)
        for email in (created.email, other.email):
            assert await crud_users.authenticate(email=email, password=RIGHT, context=no_user_context)


class TestHelpers:
    """The functions of `kwik.security` for an account without a password."""

    def test_the_fingerprint_is_that_of_no_hash(self) -> None:
        """A real one has hexadecimal digits only."""
        assert password_fingerprint(None) == NO_PASSWORD
        assert not re.fullmatch("[0-9a-f]+", NO_PASSWORD)

    @pytest.mark.parametrize("matches", [False, True])
    async def test_no_password_is_right_and_each_takes_a_check(
        self, monkeypatch: pytest.MonkeyPatch, *, matches: bool
    ) -> None:
        """Also the one of the hash that stands in for the missing one."""
        compared: list[bytes] = []

        def check(_password: bytes, hashed: bytes) -> bool:
            compared.append(hashed)
            return matches

        monkeypatch.setattr(security_core.bcrypt, "checkpw", check)

        assert verify_password(RIGHT, None) is False
        assert await check_password(RIGHT, None) is False

        assert compared == [security_core._HASH_OF_NO_ACCOUNT.encode()] * 2

    @pytest.mark.parametrize("password", ["with a \x00 in it", "\ud800", TOO_LONG])
    def test_a_password_that_bcrypt_refuses_is_no_error(self, password: str) -> None:
        """As with a hash."""
        assert verify_password(password, None) is False

    def test_a_token_tells_no_password_from_no_claim(self, settings: BaseKwikSettings) -> None:
        """An argument that is left out says nothing about the password, and None says that there is none."""
        without_claim = create_token(user_id=1, settings=settings).access_token
        without_password = create_token(user_id=1, password_hash=None, settings=settings).access_token
        with_password = create_token(user_id=1, password_hash=RIGHT, settings=settings).access_token

        assert "pwd" not in claims_of(without_claim)
        assert claims_of(without_password)["pwd"] == NO_PASSWORD
        assert claims_of(with_password)["pwd"] == password_fingerprint(RIGHT)

    def test_there_is_no_reset_token(self, settings: BaseKwikSettings) -> None:
        """It would replace a password that is not there. The error does not name the account."""
        with pytest.raises(ValueError, match="no password") as refused:
            generate_password_reset_token(email=EMAIL, settings=settings, password_hash=None)
        assert EMAIL not in str(refused.value)


class TestRefusals:
    """Every route that checks a password refuses it as a wrong one."""

    @every_route
    async def test_a_client_sees_no_difference(  # noqa: PLR0913, PLR0917
        self,
        route: str,
        client: KwikClient,
        user: User,
        other: User,
        admin_user: User,
        bcrypt_checks: list[str],
        events: list[SignInEvent],
        session: KwikAsyncSession,
        count_statements: Callable[[], int],
    ) -> None:
        """The answer, its headers, the statements and the checks by bcrypt are those of a wrong password."""
        answers, reasons = [], []
        for account in (user, other):
            account_id = account.id
            guess = await guess_at(route, client, account, admin_user)
            bcrypt_checks.clear()
            events.clear()
            before = count_statements()
            response = await guess(WRONG)
            headers = {name: value for name, value in response.headers.items() if name != HEADER_OF_EACH_ANSWER}
            sent = count_statements() - before
            answers.append((response.status_code, response.json(), headers, sent, bcrypt_checks.copy()))
            (event,) = events
            assert event.user_id == account_id
            reasons.append(event.reason)

        refused, wrong = answers
        assert refused == wrong
        assert refused[0] in REFUSALS
        assert refused[-1] == [security_core._HASH_OF_NO_ACCOUNT[:7]]
        assert reasons == ["no_password", "password"]
        await session.refresh(user)
        assert (user.hashed_password, user.email) == (None, EMAIL)

    async def test_an_unknown_email_takes_as_long(
        self, client: KwikClient, user: User, bcrypt_checks: list[str]
    ) -> None:
        """Of the two, the login tells none from the other."""
        answers = []
        for email in (user.email, NEW_EMAIL):
            bcrypt_checks.clear()
            response = await client.post(f"{LOGIN}/access-token", data={"username": email, "password": WRONG})
            answers.append((response.status_code, response.json(), bcrypt_checks.copy()))
        assert answers[0] == answers[1]

    @every_route
    async def test_a_password_that_bcrypt_cannot_check(  # noqa: PLR0913, PLR0917
        self,
        route: str,
        client: KwikClient,
        user: User,
        other: User,
        admin_user: User,
        bcrypt_checks: list[str],
        events: list[SignInEvent],
    ) -> None:
        """It costs nothing with either account, and is no event."""
        answers = []
        for account in (user, other):
            guess = await guess_at(route, client, account, admin_user)
            response = await guess(TOO_LONG)
            answers.append((response.status_code, response.json()))
        assert answers[0] == answers[1]
        assert bcrypt_checks == []
        assert events == []

    async def test_an_inactive_account(self, no_user_context: NoUserCtx, user: User) -> None:
        """The reason is the password, as with a wrong one."""
        await crud_users.update_from_values(entity_id=user.id, values={"is_active": False}, context=no_user_context)
        with pytest.raises(AuthenticationFailedError) as refused:
            await crud_users.authenticate(email=EMAIL, password=WRONG, context=no_user_context)
        assert (refused.value.reason, refused.value.user_id) == ("no_password", user.id)
        assert "password" not in str(refused.value)

    async def test_an_inactive_account_for_a_client(
        self, client: KwikClient, no_user_context: NoUserCtx, user: User, other: User, events: list[SignInEvent]
    ) -> None:
        """The answer of the login is that to a wrong password, and only the event says why."""
        await crud_users.update_from_values(entity_id=user.id, values={"is_active": False}, context=no_user_context)
        answers = []
        for email in (user.email, other.email):
            response = await client.post(f"{LOGIN}/access-token", data={"username": email, "password": WRONG})
            answers.append((response.status_code, response.json()))

        assert answers[0] == answers[1]
        assert answers[0][0] == HTTPStatus.UNAUTHORIZED
        assert [event.reason for event in events] == ["no_password", "password"]

    @every_route
    async def test_the_limiter_counts_it(  # noqa: PLR0913, PLR0917
        self,
        route: str,
        client: KwikClient,
        user: User,
        other: User,
        admin_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Otherwise the one account that never answers 429 would be known. Its 429 is that of any other."""
        # A clock that stands still, so that the seconds to wait are the same for both.
        monkeypatch.setattr(limiter_module, "_now", lambda: 0.0)
        client.app.state.login_limiter = InMemoryLoginLimiter(failures=FAILURES)
        statuses, refusals = [], []
        for account in (user, other):
            guess = await guess_at(route, client, account, admin_user)
            responses = [await guess(WRONG) for _ in range(FAILURES + 1)]
            statuses.append([response.status_code for response in responses])
            refusals.append((responses[-1].json(), responses[-1].headers["Retry-After"]))
        assert statuses[0] == statuses[1]
        assert statuses[0][-1] == HTTPStatus.TOO_MANY_REQUESTS
        assert refusals[0] == refusals[1]

    async def test_a_change_needs_a_password_to_replace(
        self, client: KwikClient, user: User, replace_crud_users: ReplaceCRUDUsers, events: list[SignInEvent]
    ) -> None:
        """Also where the application lets the account in by another check, which no first password goes by."""
        replace_crud_users(ByDirectory)

        response = await client.put(
            f"{ME}/password",
            json={"old_password": OF_THE_DIRECTORY, "new_password": NEW},
            headers=await admin_headers_for(client, user),
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json() == {"detail": AuthenticationFailedError.detail}
        assert user.hashed_password is None
        assert [event.reason for event in events] == ["no_password"]


class TestResetLinks:
    """A link for a forgotten password is for an account that has one."""

    @pytest.fixture(scope="class")
    @classmethod
    def kwik_app(cls, settings: BaseKwikSettings) -> Kwik:
        """Return an application that has the route for the page behind a link too."""
        return Kwik(settings=settings, api_router=build_api_router(), send_password_reset=send_nothing)

    @pytest.mark.parametrize("fingerprint", [NO_PASSWORD, None, "", password_fingerprint(RIGHT)])
    @pytest.mark.parametrize("typ", [{"typ": "reset"}, {}])
    async def test_no_token_works(  # noqa: PLR0913, PLR0917
        self,
        client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        no_user_context: NoUserCtx,
        fingerprint: str | None,
        typ: dict[str, str],
    ) -> None:
        """Whatever a token says of the password: that of an application, of kwik 1.18, or of a password of before."""
        claims = {**typ, "sub": user.email, "exp": datetime.now(UTC) + LATER, "pwd": fingerprint}
        token = jwt.encode(claims, settings.SECRET_KEY, algorithm=ALGORITHM)

        assert await verify_password_reset_token(token, settings, no_user_context) is None
        checked = await client.post(f"{LOGIN}/check-reset-token", json={"token": token})
        assert (checked.status_code, checked.json()) == (HTTPStatus.OK, {"valid": False})
        response = await client.post(f"{LOGIN}/reset-password", json={"token": token, "password": NEW})

        assert response.status_code == TokenValidationError.status_code
        assert user.hashed_password is None

    async def test_a_link_ends_when_the_password_is_taken_away(
        self, other: User, settings: BaseKwikSettings, session: KwikAsyncSession, no_user_context: NoUserCtx
    ) -> None:
        """Also between the look at the token and the new password."""
        token = generate_password_reset_token(email=other.email, settings=settings, password_hash=other.hashed_password)
        assert await verify_password_reset_token(token, settings, no_user_context) == other.email
        await set_hash(session, other, None)

        with pytest.raises(TokenValidationError):
            await crud_users.reset_password(email=other.email, password=NEW, context=no_user_context)

        await session.refresh(other)
        assert other.hashed_password is None
        assert await verify_password_reset_token(token, settings, no_user_context) is None


class TestAccessOfTheAccount:
    """An access token of an account without a password ends when it gets one."""

    async def test_without_sessions(
        self, legacy_client: KwikClient, user: User, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """The token says that there was no password, and a token that says nothing goes on."""
        token = create_token(user_id=user.id, password_hash=None, settings=settings).access_token
        without_claim = create_token(user_id=user.id, settings=settings).access_token
        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.OK

        await give_password(legacy_client, user, admin_user)

        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.UNAUTHORIZED
        assert (await legacy_client.get(ME, headers=bearer(without_claim))).status_code == HTTPStatus.OK
        login = {"username": user.email, "password": NEW}
        assert (await legacy_client.post(f"{LOGIN}/access-token", data=login)).status_code == HTTPStatus.OK

    async def test_a_password_that_is_taken_away(
        self, legacy_client: KwikClient, other: User, session: KwikAsyncSession, settings: BaseKwikSettings
    ) -> None:
        """The token of the time before ends too, and one for no password is none for an account that has one."""
        token = create_token(user_id=other.id, password_hash=other.hashed_password, settings=settings).access_token
        of_none = create_token(user_id=other.id, password_hash=None, settings=settings).access_token
        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.OK
        assert (await legacy_client.get(ME, headers=bearer(of_none))).status_code == HTTPStatus.UNAUTHORIZED

        await set_hash(session, other, None)
        await session.refresh(other)

        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.UNAUTHORIZED

    async def test_a_login_by_another_way(
        self, legacy_client: KwikClient, user: User, admin_user: User, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Kwik's route gives the token that ends with the first password."""
        replace_crud_users(ByDirectory)
        login = {"username": user.email, "password": OF_THE_DIRECTORY}
        token = (await legacy_client.post(f"{LOGIN}/access-token", data=login)).json()["access_token"]
        assert claims_of(token)["pwd"] == NO_PASSWORD
        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.OK

        await give_password(legacy_client, user, admin_user)

        assert (await legacy_client.get(ME, headers=bearer(token))).status_code == HTTPStatus.UNAUTHORIZED

    async def test_a_new_hash_at_the_login_of_the_handbook(
        self, client: KwikClient, user: User, session: KwikAsyncSession, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The statement of the page gives no password to an account that has none."""
        rehash = rehash_of_the_page()

        class Rehashing(ByDirectory):
            async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
                user = await super().authenticate(email=email, password=password, context=context)
                await rehash(user, password, context)
                return user

        replace_crud_users(Rehashing)
        login = {"username": user.email, "password": OF_THE_DIRECTORY}

        assert (await client.post(f"{LOGIN}/access-token", data=login)).status_code == HTTPStatus.OK

        await session.refresh(user)
        assert user.hashed_password is None

    async def test_sessions(
        self, client: KwikClient, user: User, admin_user: User, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """A session goes on and can be refreshed, until the account gets a password."""
        replace_crud_users(ByDirectory)
        login = {"username": user.email, "password": OF_THE_DIRECTORY}
        pair = (await client.post(f"{LOGIN}/access-token", data=login)).json()
        pair = (await client.post(f"{LOGIN}/refresh", json={"refresh_token": pair["refresh_token"]})).json()
        assert (await client.get(ME, headers=bearer(pair["access_token"]))).status_code == HTTPStatus.OK

        await give_password(client, user, admin_user)

        assert (await client.get(ME, headers=bearer(pair["access_token"]))).status_code == HTTPStatus.UNAUTHORIZED
        refreshed = await client.post(f"{LOGIN}/refresh", json={"refresh_token": pair["refresh_token"]})
        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED

    async def test_an_api_key(self, session: KwikAsyncSession, no_user_context: NoUserCtx, user: User) -> None:
        """It belongs to the account, and not to its password."""
        issued = await crud_api_keys.issue(name="till", user_id=user.id, context=no_user_context)
        request = Request({"type": "http"})
        for hashed_password in (None, await hash_password(NEW)):
            await set_hash(session, user, hashed_password)
            context = await verify_api_key(request=request, x_api_key=issued.key, session=session)
            assert context.user.id == user.id


class TestImpersonation:
    """Both accounts of an impersonation may be without a password."""

    @pytest.mark.parametrize("with_sessions", [False, True])
    async def test_of_such_an_account(
        self, client: KwikClient, legacy_client: KwikClient, user: User, admin_user: User, *, with_sessions: bool
    ) -> None:
        """It goes as with any other, and does not end when that account gets a password in the meantime."""
        used = client if with_sessions else legacy_client
        headers = await admin_headers_for(used, admin_user)
        began = await used.post(f"{LOGIN}/impersonate", params={"user_id": user.id}, headers=headers)
        assert began.status_code == HTTPStatus.OK
        token = began.json()["access_token"]

        assert (await used.get(ME, headers=bearer(token))).json()["email"] == user.email
        await give_password(used, user, admin_user)
        assert (await used.get(ME, headers=bearer(token))).json()["email"] == user.email
        stopped = await used.post(f"{LOGIN}/stop_impersonating", headers=bearer(token))

        assert (await used.get(ME, headers=bearer(stopped.json()["access_token"]))).json()["email"] == admin_user.email

    async def test_by_such_an_account(
        self,
        legacy_client: KwikClient,
        admin_user: User,
        regular_user: User,
        session: KwikAsyncSession,
        settings: BaseKwikSettings,
    ) -> None:
        """Without sessions each token on the way there and back ends when the impersonator gets a password."""
        admin = await session.get_one(User, admin_user.id)
        await set_hash(session, admin, None)
        await session.refresh(admin)
        token = create_token(user_id=admin.id, password_hash=None, settings=settings).access_token
        began = await legacy_client.post(
            f"{LOGIN}/impersonate", params={"user_id": regular_user.id}, headers=bearer(token)
        )
        there = began.json()["access_token"]
        stopped = await legacy_client.post(f"{LOGIN}/stop_impersonating", headers=bearer(there))
        back = stopped.json()["access_token"]
        assert [claims_of(each)["pwd"] for each in (there, back)] == [NO_PASSWORD] * 2
        statuses = [(await legacy_client.get(ME, headers=bearer(each))).status_code for each in (there, back)]
        assert statuses == [HTTPStatus.OK] * 2

        await give_password(legacy_client, admin, admin)

        statuses = [(await legacy_client.get(ME, headers=bearer(each))).status_code for each in (there, back)]
        assert statuses == [HTTPStatus.UNAUTHORIZED] * 2


class TestMeanwhile:
    """An account gets its first password, or loses the one it had, while something else goes on."""

    @pytest.mark.parametrize("gets_one", [True, False])
    async def test_a_checked_account(
        self, user: User, other: User, session: KwikAsyncSession, settings: BaseKwikSettings, *, gets_one: bool
    ) -> None:
        """No password and a password are as different as two passwords, both ways."""
        store = InMemoryAuthSessionStore()
        account = user if gets_one else other
        checked = CheckedAccount(**asdict(await CheckedAccount.of(account, session)))
        assert (checked.password_fingerprint == NO_PASSWORD) is gets_one
        issued = await open_checked_session(checked, session=session, settings=settings, store=store)
        assert decode_token(token=issued.token.access_token, settings=settings).sub == checked.user_id
        await session.commit()

        await set_hash(session, account, await hash_password(NEW) if gets_one else None)
        await session.commit()

        with pytest.raises(AuthenticationFailedError) as refused:
            await open_checked_session(checked, session=session, settings=settings, store=store)
        assert refused.value.reason == "changed"

    @pytest.mark.parametrize("gets_one", [True, False])
    @every_route
    async def test_a_check_of_a_password(
        self,
        route: str,
        concurrent_client: KwikClient,
        admin_user: User,
        monkeypatch: pytest.MonkeyPatch,
        *,
        gets_one: bool,
    ) -> None:
        """The change is committed while the password is checked, and nothing goes by the one of before."""
        sessions: Sessions = concurrent_client.app.state.SessionLocal
        before = None if gets_one else await hash_password(RIGHT)
        after = await hash_password(NEW) if gets_one else None
        async with sessions.begin() as session:
            account = await crud_users.create_from_values(
                values=values_of() | {"hashed_password": before}, context=Context(session=session, user=None)
            )
        guess = await guess_at(route, concurrent_client, account, admin_user)
        real = check_password

        async def changed_meanwhile(password: str, hashed_password: str | None) -> bool:
            result = await real(password, hashed_password)
            async with sessions.begin() as session:
                await set_hash(session, account, after)
            return result

        monkeypatch.setattr(users_module, "check_password", changed_meanwhile)
        monkeypatch.setattr(users_endpoints, "check_password", changed_meanwhile)

        response = await guess(RIGHT)

        assert response.status_code in REFUSALS
        async with sessions() as session:
            now = await session.get_one(User, account.id)
        assert (now.hashed_password, now.email) == (after, EMAIL)

    async def test_a_change_after_a_check_by_another_way(
        self, no_user_context: NoUserCtx, user: User, session: KwikAsyncSession, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The first password of somebody else is not replaced by it."""
        replace_crud_users(ByDirectory)
        first = await hash_password(NEW)
        change = UserPasswordChange(old_password=OF_THE_DIRECTORY, new_password=RIGHT)
        assert user.hashed_password is None
        await set_hash(session, user, first)

        with pytest.raises(AuthenticationFailedError):
            await crud_users.change_password(user_id=user.id, obj_in=change, context=no_user_context)

        await session.refresh(user)
        assert user.hashed_password == first
