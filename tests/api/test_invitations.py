"""
The link with which somebody who was invited sets a first password: from `invite` to the first login.

Whoever has the link gets the account, so most of this is about when it does not work. A client gets the same answer
then, whatever the reason.
"""

import asyncio
import logging
import re
import sys
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Annotated, Any

import jwt
import pytest
from fastapi import APIRouter, Depends
from sqlalchemy import delete, text, update

import kwik._security_core as security_core
import kwik.crud.users as users_module
from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import InMemoryLoginLimiter, PasswordResetLimiters
from kwik.core.enum import Permissions
from kwik.crud import Context, CRUDUsers, Invitation, crud_roles, crud_users
from kwik.exceptions import (
    AccessDeniedError,
    AuthenticationFailedError,
    InactiveUserError,
    PasswordAlreadySetError,
    PasswordTooLongError,
)
from kwik.exceptions.base import TokenValidationError
from kwik.mail import Email, MailError, MailSender, MemorySender
from kwik.security import (
    ALGORITHM,
    authenticate_from_token,
    create_refresh_token,
    create_token,
    decode_token,
    generate_password_reset_token,
    hash_password,
    verify_invitation_token,
    verify_password,
    verify_password_reset_token,
)
from kwik.testing import using
from kwik.testing.query_counting import captured_statements
from tests.app_models import User
from tests.support import admin_headers_for, serving, until_one_waits

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    import httpx2
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.sql.base import ExecutableOption
    from sqlalchemy.sql.dml import UpdateBase

    from kwik.auth import InMemoryAuthSessionStore, LoginAttempt, PasswordReset, SignInEvent
    from kwik.crud import MaybeUserCtx, NoUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.shared import ReplaceCRUDUsers

    type Sessions = async_sessionmaker[KwikAsyncSession]
    type Act = Callable[[], Awaitable[object]]

API = "/api/v1"
LOGIN = f"{API}/login"
RESET = f"{LOGIN}/reset-password"
CHECK = f"{LOGIN}/check-reset-token"
USERS = f"{API}/users"
ME = f"{USERS}/me"
INVITATIONS = f"{API}/invitations"

EMAIL = "ada@example.com"
OTHER_EMAIL = "grace@example.com"
NEW_EMAIL = "lovelace@example.com"
RIGHT = "the-right-password"
NEW = "another-password"
OTHER = "the-password-of-meanwhile"
TOO_SHORT = "short"
FAILURE = "failed on purpose"
TOO_LONG = "x" * 73
NOBODY = 999_999
OUT_OF_RANGE = 2**40
LATER = timedelta(minutes=5)
TWO_REQUESTS = 2
# Only ends a test whose requests wait for each other.
MEETING_TIMEOUT = 30.0
INVALID = (HTTPStatus.BAD_REQUEST, {"detail": TokenValidationError.detail})
SENT = (HTTPStatus.ACCEPTED, {"msg": "The invitation is on its way"})
DONE = (HTTPStatus.OK, {"msg": "Password updated successfully"})

PAGE = Path(__file__).parents[2] / "docs" / "handbook" / "docs" / "authentication.md"
EXAMPLE = re.compile(r"\{#inviting\}.*?```python\n(.*?)```", re.DOTALL)


class StrictUsers(CRUDUsers):
    """The users of an application that takes some accounts for inactive whose column says that they are active."""

    @staticmethod
    def is_active(user: User) -> User:
        """Refuse everybody of one name, with an error of its own."""
        if user.surname == "Suspended":
            raise AccessDeniedError(detail="Suspended")
        return CRUDUsers.is_active(user)


class LenientUsers(CRUDUsers):
    """The users of an application that gives inactive accounts a password too."""

    @staticmethod
    def is_active(user: User) -> User:
        """Refuse nobody."""
        return user


class HidingUsers(CRUDUsers):
    """The users of an application whose `get` does not find everybody."""

    async def get(
        self, *, entity_id: int, context: MaybeUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> User | None:
        """Leave out one name."""
        user = await super().get(entity_id=entity_id, context=context, options=options)
        return None if user is None or user.surname == "Hidden" else user


class DetachedUsers(CRUDUsers):
    """The users of an application whose `get` gives an object that is in no session, as one from a cache."""

    async def get(
        self, *, entity_id: int, context: MaybeUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> User | None:
        """Take the object out of the session."""
        user = await super().get(entity_id=entity_id, context=context, options=options)
        if user is not None:
            context.session.expunge(user)
        return user


class ByDirectory(CRUDUsers):
    """The users of an application that asks another service for the password."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Look at no hash."""
        user = await self.get_by_email(email=email, context=context)
        if user is None or password != RIGHT:
            raise AuthenticationFailedError
        return user


def values_of(email: str = EMAIL, **others: object) -> dict[str, object]:
    """Return the values of an account without a password."""
    return {"name": "Ada", "surname": "Lovelace", "email": email} | others


def claims_of(token: str) -> dict[str, Any]:
    """Return what a token says."""
    return jwt.decode(token, options={"verify_signature": False})


def bearer(token: str) -> dict[str, str]:
    """Return the header with the token."""
    return {"Authorization": f"Bearer {token}"}


def said(response: httpx2.Response) -> tuple[int, object]:
    """Return what a client gets to see."""
    return response.status_code, response.json()


async def send_nothing(_reset: PasswordReset) -> None:
    """Stand for the function with which an application has the route for the page behind a link."""


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore) -> Kwik:
    """Return an application that has both routes."""
    return Kwik(
        settings=settings,
        api_router=build_api_router(),
        auth_session_store=auth_store,
        send_password_reset=send_nothing,
    )


@pytest.fixture
async def user(no_user_context: NoUserCtx) -> User:
    """Return an active account without a password."""
    return await crud_users.create_from_values(values=values_of(), context=no_user_context)


@pytest.fixture
async def other(user_factory: UserFactory) -> User:
    """Return an account with a password."""
    return await user_factory(name="grace", email=OTHER_EMAIL, password=RIGHT)


@pytest.fixture
def events(client: KwikClient) -> list[SignInEvent]:
    """Return what the application is told."""
    told: list[SignInEvent] = []

    async def listen(event: SignInEvent, _session: AsyncSession) -> None:
        told.append(event)

    client.app.state.on_sign_in_event = listen
    return told


@pytest.fixture
def hashed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return each password that `crud_users` has hashed."""
    passwords: list[str] = []

    async def noted(password: str) -> str:
        passwords.append(password)
        return await hash_password(password)

    monkeypatch.setattr(users_module, "hash_password", noted)
    return passwords


async def write(session: AsyncSession, user: User, **values: object) -> None:
    """Write to the row of a user past the object."""
    await session.execute(
        update(User).where(User.id == user.id).values(**values).execution_options(synchronize_session=False)
    )


async def token_of(user: User, settings: BaseKwikSettings) -> str:
    """Return the token of an invitation."""
    return (await crud_users.invite(user=user, settings=settings)).token


async def use(client: KwikClient, token: str, password: str = NEW) -> httpx2.Response:
    """Set a password with a link."""
    return await client.post(RESET, json={"token": token, "password": password})


async def log_in(client: KwikClient, password: str, email: str = EMAIL) -> httpx2.Response:
    """Log somebody in."""
    return await client.post(f"{LOGIN}/access-token", data={"username": email, "password": password})


class TestMakingTheLink:
    """`crud_users.invite` makes a link, and only for an account that it can give a password."""

    async def test_what_the_token_says(self, user: User, settings: BaseKwikSettings) -> None:
        """It names the account by its id and its email, and ends when the invitation says."""
        began = datetime.now(UTC).replace(microsecond=0)
        invitation = await crud_users.invite(user=user, settings=settings)
        ended = datetime.now(UTC)

        claims = claims_of(invitation.token)
        begins = claims.pop("nbf")
        assert claims == {
            "typ": "invite",
            "sub": str(user.id),
            "email": EMAIL,
            "exp": int(invitation.expires_at.timestamp()),
        }
        assert began.timestamp() <= begins <= ended.timestamp()
        assert invitation.expires_at.tzinfo is UTC
        assert invitation.expires_at.microsecond == 0
        lasts = timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)
        assert began + lasts <= invitation.expires_at <= ended + lasts

    async def test_the_token_is_not_in_its_text(self, user: User, settings: BaseKwikSettings) -> None:
        """Whoever logs the invitation does not log the link, and nobody changes it."""
        invitation = await crud_users.invite(user=user, settings=settings)
        assert invitation.token not in f"{invitation!r} {invitation}"
        assert invitation == Invitation(invitation.token, invitation.expires_at)
        with pytest.raises(FrozenInstanceError):
            invitation.token = ""  # type: ignore[misc]

    async def test_it_sends_and_changes_nothing(
        self, user: User, settings: BaseKwikSettings, session: KwikAsyncSession, count_statements: Callable[[], int]
    ) -> None:
        """What counts is looked at when the link is used."""
        before = count_statements()
        await crud_users.invite(user=user, settings=settings)
        assert count_statements() == before
        assert not session.dirty

    async def test_an_account_with_a_password(self, other: User, settings: BaseKwikSettings) -> None:
        """There is nothing to invite to."""
        with pytest.raises(PasswordAlreadySetError) as refused:
            await crud_users.invite(user=other, settings=settings)
        assert (refused.value.status_code, refused.value.code) == (HTTPStatus.CONFLICT, "password_already_set")
        assert OTHER_EMAIL not in str(refused.value)

    async def test_an_inactive_account(
        self, user: User, settings: BaseKwikSettings, no_user_context: NoUserCtx
    ) -> None:
        """Whoever was deactivated is not let in by a link."""
        await crud_users.update_from_values(entity_id=user.id, values={"is_active": False}, context=no_user_context)
        with pytest.raises(InactiveUserError):
            await crud_users.invite(user=user, settings=settings)

    async def test_an_account_that_the_application_takes_for_inactive(
        self, user: User, settings: BaseKwikSettings, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Its error is the one that the caller gets."""
        replace_crud_users(StrictUsers)
        user.surname = "Suspended"
        with pytest.raises(AccessDeniedError, match="Suspended"):
            await crud_users.invite(user=user, settings=settings)

    async def test_a_user_who_was_not_flushed(self, settings: BaseKwikSettings) -> None:
        """Nobody has an id then, which the token needs. The error says what to do."""
        with pytest.raises(ValueError, match="flush"):
            await crud_users.invite(user=User(**values_of()), settings=settings)

    async def test_the_settings_in_use(self, user: User, settings: BaseKwikSettings) -> None:
        """They sign the token, and say how long it works, unless the call has others."""
        in_use = settings.model_copy(update={"SECRET_KEY": "i" * 32, "PASSWORD_RESET_TOKEN_EXPIRE_MINUTES": 1})
        with using(settings=in_use):
            invitation = await crud_users.invite(user=user)
            given = await crud_users.invite(user=user, settings=settings)
        assert jwt.decode(invitation.token, in_use.SECRET_KEY, algorithms=[ALGORITHM])
        assert invitation.expires_at <= datetime.now(UTC) + timedelta(minutes=1)
        assert jwt.decode(given.token, settings.SECRET_KEY, algorithms=[ALGORITHM])

    async def test_without_settings(self, user: User) -> None:
        """The error has both ways to give them."""
        with pytest.raises(
            TypeError, match=r"invite has no settings: write `settings = use_settings.*invite\(.*settings="
        ):
            await crud_users.invite(user=user)


class TestFirstPassword:
    """The way from the invitation to the first login."""

    async def test_from_the_invitation_to_a_login(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, events: list[SignInEvent]
    ) -> None:
        """The application is told whose password it is, and that it came with an invitation."""
        token = await token_of(user, settings)
        assert (await log_in(client, NEW)).status_code == HTTPStatus.UNAUTHORIZED
        events.clear()

        assert said(await use(client, token)) == DONE

        (event,) = events
        assert (event.name, event.reason, event.user_id, event.by_user_id, event.session_id) == (
            "password_changed",
            "invitation",
            user.id,
            None,
            None,
        )
        assert not [secret for secret in (token, NEW) if secret in repr(event)]
        assert (await log_in(client, NEW)).status_code == HTTPStatus.OK

    async def test_a_link_works_once(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, session: KwikAsyncSession
    ) -> None:
        """Every link that was sent ends with the first password, and until then each of them works."""
        first, second = await token_of(user, settings), await token_of(user, settings)
        for token in (first, second):
            assert await self.valid(client, token)

        assert said(await use(client, first)) == DONE

        for token in (first, second):
            assert not await self.valid(client, token)
            assert said(await use(client, token, OTHER)) == INVALID
        await session.refresh(user)
        assert verify_password(NEW, user.hashed_password)

    @staticmethod
    async def valid(client: KwikClient, token: str) -> bool:
        """Ask the route for the page behind the link."""
        response = await client.post(CHECK, json={"token": token})
        assert response.status_code == HTTPStatus.OK
        assert response.json().keys() == {"valid"}
        return response.json()["valid"]

    async def test_the_sessions_of_before_end(
        self,
        client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        events: list[SignInEvent],
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """Somebody may have signed in by another way."""
        replace_crud_users(ByDirectory)
        pair = (await log_in(client, RIGHT)).json()
        assert (await client.get(ME, headers=bearer(pair["access_token"]))).status_code == HTTPStatus.OK
        events.clear()

        assert said(await use(client, await token_of(user, settings))) == DONE

        assert (await client.get(ME, headers=bearer(pair["access_token"]))).status_code == HTTPStatus.UNAUTHORIZED
        assert [event.ended_session_ids for event in events] == [(claims_of(pair["access_token"])["sid"],)]

    async def test_a_token_without_a_session_ends(
        self, legacy_client: KwikClient, user: User, settings: BaseKwikSettings
    ) -> None:
        """It says that there was no password."""
        access = create_token(user_id=user.id, password_hash=None, settings=settings).access_token
        assert (await legacy_client.get(ME, headers=bearer(access))).status_code == HTTPStatus.OK

        assert said(await use(legacy_client, await token_of(user, settings))) == DONE

        assert (await legacy_client.get(ME, headers=bearer(access))).status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize("password", [TOO_SHORT, TOO_LONG])
    async def test_a_password_that_is_refused(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, password: str
    ) -> None:
        """The answer is that of a reset, comes before a look at the token, and leaves the link as it was."""
        token = await token_of(user, settings)
        refused, without_a_link = [await use(client, each, password) for each in (token, "no token")]

        assert refused.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert refused.json() == without_a_link.json()
        assert said(await use(client, token)) == DONE

    async def test_it_works_again_without_a_password(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, session: KwikAsyncSession
    ) -> None:
        """Somebody has taken the password away before the link has expired. The handbook warns of it."""
        token = await token_of(user, settings)
        assert said(await use(client, token)) == DONE
        await write(session, user, hashed_password=None)
        await session.refresh(user)

        assert await self.valid(client, token)

    async def test_a_token_without_a_session_works_again_without_a_password(
        self, legacy_client: KwikClient, user: User, settings: BaseKwikSettings, session: KwikAsyncSession
    ) -> None:
        """As the link does, and the handbook warns of it too."""
        access = create_token(user_id=user.id, password_hash=None, settings=settings).access_token
        assert said(await use(legacy_client, await token_of(user, settings))) == DONE
        assert (await legacy_client.get(ME, headers=bearer(access))).status_code == HTTPStatus.UNAUTHORIZED
        await write(session, user, hashed_password=None)
        await session.refresh(user)

        assert (await legacy_client.get(ME, headers=bearer(access))).status_code == HTTPStatus.OK

    async def test_the_limiters_forget_the_account(
        self, client: KwikClient, user: User, settings: BaseKwikSettings
    ) -> None:
        """As after a reset, somebody who has tried too often can log in at once. A dead link clears nothing."""
        cleared: list[LoginAttempt] = []

        class Noting(InMemoryLoginLimiter):
            async def succeeded(self, attempt: LoginAttempt) -> None:
                cleared.append(attempt)
                await super().succeeded(attempt)

        client.app.state.login_limiter = Noting(failures=1)
        client.app.state.password_reset_limiters = PasswordResetLimiters(account=Noting())
        token = await token_of(user, settings)
        for status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS):
            assert (await log_in(client, NEW)).status_code == status

        assert said(await use(client, token)) == DONE
        assert [(each.purpose, each.username) for each in cleared] == [
            ("login", EMAIL),
            ("password-reset-mail", str(user.id)),
        ]
        cleared.clear()
        assert said(await use(client, token)) == INVALID
        assert cleared == []

        assert (await log_in(client, NEW)).status_code == HTTPStatus.OK


class TestDeadLinks:
    """Whatever the reason, the answer, and the work before it, are those of a link for a forgotten password."""

    REASONS = pytest.mark.parametrize(
        "reason", ["used", "deactivated", "another email", "the email in capitals", "deleted", "somebody else's"]
    )

    @staticmethod
    async def end(reason: str, user: User, session: KwikAsyncSession) -> None:
        """Let something happen after which a link for `user` must not work."""
        changes: dict[str, dict[str, object]] = {
            "used": {"hashed_password": await hash_password(OTHER)},
            "deactivated": {"is_active": False},
            "another email": {"email": NEW_EMAIL},
            "the email in capitals": {"email": EMAIL.upper()},
        }
        if reason in changes:
            await write(session, user, **changes[reason])
        else:
            await session.execute(delete(User).where(User.id == user.id))
            if reason == "somebody else's":
                # One has the email of the deleted account, and another one its id.
                session.add_all([User(**values_of()), User(**values_of(NEW_EMAIL), id=user.id)])
                await session.flush()
        session.expire_all()

    @REASONS
    async def test_the_client_sees_no_difference(  # noqa: PLR0913, PLR0917
        self,
        client: KwikClient,
        user: User,
        other: User,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        hashed: list[str],
        events: list[SignInEvent],
        reason: str,
    ) -> None:
        """One statement and no hash, as for a reset link that was used, so the time does not tell it either."""
        token = await token_of(user, settings)
        reset = generate_password_reset_token(email=OTHER_EMAIL, settings=settings, password_hash=other.hashed_password)
        assert said(await use(client, reset)) == DONE
        await self.end(reason, user, session)
        hashed.clear()
        events.clear()

        answers = []
        for each in (token, reset):
            for path, body in ((RESET, {"token": each, "password": NEW}), (CHECK, {"token": each})):
                session.expunge_all()
                with captured_statements(session.get_bind()) as statements:
                    response = await client.post(path, json=body)
                answers.append((*said(response), len(statements)))

        of_the_invitation, of_the_reset = answers[:2], answers[2:]
        assert of_the_invitation == of_the_reset == [(*INVALID, 1), (HTTPStatus.OK, {"valid": False}, 1)]
        assert hashed == []
        assert events == []

    async def test_what_cannot_be_read(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, count_statements: Callable[[], int]
    ) -> None:
        """One that has expired, is not valid yet, or has another signature needs no statement, as a reset token."""
        over = settings.model_copy(update={"PASSWORD_RESET_TOKEN_EXPIRE_MINUTES": -1})
        foreign = settings.model_copy(update={"SECRET_KEY": "f" * 32})
        early = claims_of(await token_of(user, settings)) | {"nbf": datetime.now(UTC) + LATER}
        tokens = [
            await token_of(user, over),
            await token_of(user, foreign),
            jwt.encode(early, settings.SECRET_KEY, algorithm=ALGORITHM),
            await token_of(user, settings) + "x",
        ]
        before = count_statements()
        for token in tokens:
            assert said(await use(client, token)) == INVALID
            assert said(await client.post(CHECK, json={"token": token})) == (HTTPStatus.OK, {"valid": False})
        assert count_statements() == before

    @pytest.mark.parametrize(
        "changes",
        [
            {"sub": "ada"},
            {"sub": ""},
            {"sub": None},
            {"sub": str(OUT_OF_RANGE)},
            {"sub": str(NOBODY)},
            {"email": None},
            {"email": [EMAIL]},
            {"email": ""},
        ],
    )
    async def test_a_token_that_says_something_else(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, changes: dict[str, object]
    ) -> None:
        """Signed with the key of the application, and no error of the server."""
        claims = claims_of(await token_of(user, settings)) | changes
        for each in (claims, {name: value for name, value in claims.items() if name not in changes}):
            token = jwt.encode(
                {name: value for name, value in each.items() if value is not None or name != "sub"},
                settings.SECRET_KEY,
                algorithm=ALGORITHM,
            )
            assert said(await use(client, token)) == INVALID

    @REASONS
    async def test_the_method_gives_one_error(
        self,
        user: User,
        session: KwikAsyncSession,
        no_user_context: NoUserCtx,
        reason: str,
    ) -> None:
        """Also for who calls it without a look at the token. What the caller commits later writes nothing."""
        user_id = user.id
        await self.end(reason, user, session)
        before = (await session.execute(text("SELECT * FROM users ORDER BY id"))).all()

        with pytest.raises(TokenValidationError) as refused:
            await crud_users.set_first_password(user_id=user_id, email=EMAIL, password=NEW, context=no_user_context)
        await session.flush()

        assert refused.value.detail == TokenValidationError.detail
        assert (await session.execute(text("SELECT * FROM users ORDER BY id"))).all() == before

    async def test_a_password_that_bcrypt_refuses(self, user: User, no_user_context: NoUserCtx) -> None:
        """A caller without a schema gets the error that says so, as from the other methods."""
        with pytest.raises(PasswordTooLongError):
            await crud_users.set_first_password(
                user_id=user.id, email=EMAIL, password=TOO_LONG, context=no_user_context
            )


class TestKinds:
    """No token passes for another kind."""

    async def test_an_invitation_is_no_other_token(  # noqa: PLR0913, PLR0917
        self,
        client: KwikClient,
        legacy_client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        no_user_context: NoUserCtx,
        session: KwikAsyncSession,
    ) -> None:
        """Not at a route, and not in a function of `kwik.security`."""
        token = await token_of(user, settings)
        for each in (client, legacy_client):
            answers = [
                await each.get(ME, headers=bearer(token)),
                await each.put(ME, json={"name": "Eve"}, headers=bearer(token)),
                await each.post(f"{LOGIN}/test-token", headers=bearer(token)),
                await each.post(f"{LOGIN}/logout", headers=bearer(token)),
                await each.post(f"{LOGIN}/is_impersonating", headers=bearer(token)),
                await each.post(f"{LOGIN}/stop_impersonating", headers=bearer(token)),
            ]
            assert [answer.is_error for answer in answers] == [True] * len(answers)
        refreshed = await client.post(f"{LOGIN}/refresh", json={"refresh_token": token})
        assert refreshed.status_code in {HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED}

        for kind in ("access", "refresh"):
            with pytest.raises(TokenValidationError):
                decode_token(token=token, settings=settings, token_type=kind)
        with pytest.raises(TokenValidationError):
            security_core._decode_expired_refresh_token(token=token, settings=settings)
        with pytest.raises(TokenValidationError):
            await authenticate_from_token(token=token, settings=settings, session=session)
        assert await verify_password_reset_token(token, settings, no_user_context) is None
        assert await verify_invitation_token(token, settings, no_user_context) == (user.id, EMAIL)

    async def test_an_invitation_resets_no_password(
        self, client: KwikClient, other: User, settings: BaseKwikSettings, no_user_context: NoUserCtx
    ) -> None:
        """Also one that names the email where a reset token does, and the password that there is."""
        reset = claims_of(
            generate_password_reset_token(email=OTHER_EMAIL, settings=settings, password_hash=other.hashed_password)
        )
        for changes in ({}, {"email": OTHER_EMAIL}, {"email": OTHER_EMAIL, "sub": str(other.id)}):
            claims = reset | {"typ": "invite"} | changes
            token = jwt.encode(claims, settings.SECRET_KEY, algorithm=ALGORITHM)
            assert await verify_password_reset_token(token, settings, no_user_context) is None
            assert said(await use(client, token)) == INVALID
        assert verify_password(RIGHT, other.hashed_password)

    async def test_no_other_token_is_an_invitation(
        self, client: KwikClient, user: User, other: User, settings: BaseKwikSettings, no_user_context: NoUserCtx
    ) -> None:
        """Each names the same account, and some of them also its email."""
        access = create_token(user_id=user.id, password_hash=None, settings=settings).access_token
        of_a_session = create_token(user_id=user.id, session_id="one", settings=settings).access_token
        refresh = create_refresh_token(
            user_id=user.id, session_id="one", token_id="one", expires_at=datetime.now(UTC) + LATER, settings=settings
        )
        reset = generate_password_reset_token(email=OTHER_EMAIL, settings=settings, password_hash=other.hashed_password)
        invitation = claims_of(await token_of(user, settings))
        claims = [claims_of(each) for each in (access, of_a_session, refresh, reset)]
        claims += [each | {"email": EMAIL, "sub": str(user.id)} for each in claims]
        claims += [invitation | {"typ": typ} for typ in ("reset", "access", "refresh", "Invite", None)]
        claims.append({name: value for name, value in invitation.items() if name != "typ"})

        for each in claims:
            token = jwt.encode(each, settings.SECRET_KEY, algorithm=ALGORITHM)
            assert await verify_invitation_token(token, settings, no_user_context) is None
            if each.get("sub") == str(user.id):
                assert said(await use(client, token)) == INVALID
        assert user.hashed_password is None


class TestReplacedMethods:
    """What a class of the application says about an account counts for its links too."""

    @pytest.mark.parametrize(("replaced", "surname"), [(StrictUsers, "Suspended"), (HidingUsers, "Hidden")])
    async def test_an_account_that_the_application_refuses(  # noqa: PLR0913, PLR0917
        self,
        client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        no_user_context: NoUserCtx,
        session: KwikAsyncSession,
        replace_crud_users: ReplaceCRUDUsers,
        replaced: type[CRUDUsers],
        surname: str,
    ) -> None:
        """Its link is dead as any other, and the client does not get the error of the application."""
        replace_crud_users(replaced)
        token = await token_of(user, settings)
        user.surname = surname
        await session.flush()

        assert said(await client.post(CHECK, json={"token": token})) == (HTTPStatus.OK, {"valid": False})
        assert said(await use(client, token)) == INVALID
        with pytest.raises(TokenValidationError):
            await crud_users.set_first_password(user_id=user.id, email=EMAIL, password=NEW, context=no_user_context)

        user.surname = "Lovelace"
        await session.flush()
        assert said(await use(client, token)) == DONE

    async def test_an_application_that_gives_inactive_accounts_a_password(
        self,
        client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """Every step goes by the same method, so a link that is made works too."""
        replace_crud_users(LenientUsers)
        user.is_active = False
        await session.flush()

        assert said(await use(client, await token_of(user, settings))) == DONE

        await session.refresh(user)
        assert not user.is_active
        assert verify_password(NEW, user.hashed_password)

    async def test_an_object_that_is_in_no_session(
        self, client: KwikClient, user: User, settings: BaseKwikSettings, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Its password is written all the same."""
        token = await token_of(user, settings)
        replace_crud_users(DetachedUsers)

        assert said(await use(client, token)) == DONE

        assert (await log_in(client, NEW)).status_code == HTTPStatus.OK


class TestSecrecy:
    """Nobody but the caller of `invite` sees the token."""

    async def test_neither_the_log_nor_an_answer_has_it(  # noqa: PLR0913, PLR0917
        self,
        client: KwikClient,
        user: User,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When it is made, checked, refused and used, and when something fails meanwhile."""
        caplog.set_level(logging.DEBUG)
        token = await token_of(user, settings)
        failures: list[str] = []

        async def fail(given: object, *_: object) -> str:
            failures.append(repr(given))
            raise RuntimeError(FAILURE)

        client.app.state.on_sign_in_event = fail
        with monkeypatch.context() as broken:
            broken.setattr(users_module, "hash_password", fail)
            with pytest.raises(RuntimeError, match=FAILURE) as raised:
                await use(client, token)
        answers = [
            await client.post(CHECK, json={"token": token}),
            await use(client, token, TOO_SHORT),
            await client.get(ME, headers=bearer(token)),
            await client.post(f"{LOGIN}/refresh", json={"refresh_token": token}),
            await use(client, token),
            await use(client, token),
        ]

        assert [answer.is_success for answer in answers] == [True, False, False, False, True, False]
        # The function of the application has failed at the event, which writes the traceback.
        assert [message for message in loguru_messages if FAILURE in message]
        signature = token.rpartition(".")[2]
        texts = [*loguru_messages, caplog.text, str(raised.value), *failures, *(answer.text for answer in answers)]
        assert not [each for each in texts if signature in each]


class TestAtOnce:
    """Two things happen to an account at the same time, with real commits."""

    @pytest.fixture
    def sessions(self, concurrent_client: KwikClient) -> Sessions:
        """Return the factory of sessions on the database of the test."""
        return concurrent_client.app.state.SessionLocal

    @pytest.fixture
    async def invited(self, sessions: Sessions) -> User:
        """Return an account without a password that is committed."""
        async with sessions.begin() as session:
            return await crud_users.create_from_values(values=values_of(), context=Context(session=session, user=None))

    @staticmethod
    async def stored(sessions: Sessions, user: User) -> User | None:
        """Return the user as the database has it."""
        async with sessions() as session:
            return await session.get(User, user.id)

    @staticmethod
    def meanwhile(monkeypatch: pytest.MonkeyPatch, act: Act) -> None:
        """Run `act` once, when `crud_users` next hashes a password."""

        async def and_act(password: str) -> str:
            monkeypatch.setattr(users_module, "hash_password", hash_password)
            await act()
            return await hash_password(password)

        monkeypatch.setattr(users_module, "hash_password", and_act)

    @pytest.mark.parametrize("links", [1, 2])
    async def test_of_two_requests_one_counts(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        invited: User,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        links: int,
    ) -> None:
        """With one link or with two. Both were right when they were checked, and the second one waits for the first."""
        checked = asyncio.Barrier(TWO_REQUESTS)

        async def hash_together(password: str) -> str:
            async with asyncio.timeout(MEETING_TIMEOUT):
                await checked.wait()
            return await hash_password(password)

        monkeypatch.setattr(users_module, "hash_password", hash_together)
        tokens = [await token_of(invited, settings)] * TWO_REQUESTS
        if links == TWO_REQUESTS:
            lasts_longer = settings.model_copy(update={"PASSWORD_RESET_TOKEN_EXPIRE_MINUTES": 9999})
            tokens[1] = await token_of(invited, lasts_longer)
        assert len(set(tokens)) == links

        responses = await asyncio.gather(
            *(use(concurrent_client, token, password) for token, password in zip(tokens, (NEW, OTHER), strict=True))
        )

        by_status = {response.status_code: password for response, password in zip(responses, (NEW, OTHER), strict=True)}
        assert sorted(said(response) for response in responses) == [DONE, INVALID]
        assert verify_password(by_status[HTTPStatus.OK], (await self.stored(sessions, invited)).hashed_password)

    @pytest.mark.parametrize("first", ["the link", "the administrator"])
    async def test_an_administrator_sets_a_password_too(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        invited: User,
        admin_user: User,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        first: str,
    ) -> None:
        """Whoever comes first, the password of the administrator is the one that stays."""
        token = await token_of(invited, settings)
        headers = await admin_headers_for(concurrent_client, admin_user)
        answers: dict[str, httpx2.Response] = {}

        async def by_link() -> None:
            answers["the link"] = await use(concurrent_client, token)

        async def by_administrator() -> None:
            answers["the administrator"] = await concurrent_client.put(
                f"{USERS}/{invited.id}/reset-password", json={"new_password": OTHER}, headers=headers
            )

        # The one that begins has looked at the account, and hashes the password while the other one commits.
        begins, commits = (by_administrator, by_link) if first == "the link" else (by_link, by_administrator)
        self.meanwhile(monkeypatch, commits)
        await begins()

        assert answers["the administrator"].status_code == HTTPStatus.OK
        assert said(answers["the link"]) == (DONE if first == "the link" else INVALID)
        assert verify_password(OTHER, (await self.stored(sessions, invited)).hashed_password)

    @pytest.mark.parametrize("change", ["hashed_password", "email", "is_active", "nothing"])
    async def test_it_waits_for_who_holds_the_account(
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        invited: User,
        settings: BaseKwikSettings,
        change: str,
    ) -> None:
        """What a transaction writes that ends only then counts, and not what the link has found before."""
        values: dict[str, object] = {
            "hashed_password": await hash_password(OTHER),
            "email": NEW_EMAIL,
            "is_active": False,
            "nothing": "Ada",
        }
        written = {"name" if change == "nothing" else change: values[change]}
        token = await token_of(invited, settings)

        async with sessions.begin() as session:
            await write(session, invited, **written)
            using_it = asyncio.create_task(use(concurrent_client, token))
            await until_one_waits(sessions)
            assert not using_it.done()

        assert said(await using_it) == (DONE if change == "nothing" else INVALID)
        after = await self.stored(sessions, invited)
        assert verify_password(NEW, after.hashed_password) is (change == "nothing")
        assert {name: getattr(after, name) for name in written} == written

    @pytest.mark.parametrize("begun", [False, True])
    @pytest.mark.parametrize("change", ["hashed_password", "email", "is_active", "deleted"])
    async def test_what_the_session_has_read_before_does_not_count(
        self, sessions: Sessions, invited: User, change: str, *, begun: bool
    ) -> None:
        """A caller holds the user as they were. The row decides, and no later commit of the caller writes."""
        values: dict[str, object] = {"hashed_password": await hash_password(OTHER), "email": NEW_EMAIL}
        statement: UpdateBase = (
            delete(User) if change == "deleted" else update(User).values({change: values.get(change, False)})
        )
        async with sessions() as session:
            context = Context(session=session, user=None)
            held = await session.get_one(User, invited.id)
            if not begun:
                await session.commit()
            async with sessions.begin() as meanwhile:
                await meanwhile.execute(statement.where(User.id == invited.id))

            with pytest.raises(TokenValidationError):
                await crud_users.set_first_password(user_id=held.id, email=EMAIL, password=NEW, context=context)
            assert held.hashed_password is None
            await session.commit()

        after = await self.stored(sessions, invited)
        if change == "deleted":
            assert after is None
        else:
            assert after.hashed_password == (values["hashed_password"] if change == "hashed_password" else None)

    async def test_no_connection_is_held_while_it_is_hashed(
        self, sessions: Sessions, invited: User, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transaction of the caller stays open."""
        in_transaction: list[bool] = []
        async with sessions() as session:
            context = Context(session=session, user=None)

            async def note(password: str) -> str:
                in_transaction.append(session.in_transaction())
                return await hash_password(password)

            monkeypatch.setattr(users_module, "hash_password", note)
            token = await token_of(invited, settings)
            for begins in (False, True):
                if begins:
                    await session.execute(text("SELECT set_config('app.tenant', 'acme', true)"))
                checked = await verify_invitation_token(token, settings, context)
                assert checked == (invited.id, EMAIL)
                await crud_users.set_first_password(user_id=checked[0], email=checked[1], password=NEW, context=context)
                if begins:
                    assert await session.scalar(text("SELECT current_setting('app.tenant', true)")) == "acme"
                await session.rollback()
        assert in_transaction == [False, True]


class TestHandbook:
    """The route of the handbook with which an administrator invites somebody, as the page has it."""

    @pytest.fixture
    async def users(
        self, settings: BaseKwikSettings, session: KwikAsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> AsyncGenerator[IdentityAwareTestClient]:
        """Return a client of an application with the route, and with the routes of kwik."""
        found = EXAMPLE.search(PAGE.read_text("utf-8"))
        assert found is not None
        outbox = MemorySender()
        mail = ModuleType("myapp.mail")
        mail.Mail = Annotated[MailSender, Depends(lambda: outbox)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "myapp", ModuleType("myapp"))
        monkeypatch.setitem(sys.modules, "myapp.mail", mail)
        page: dict[str, Any] = {"__name__": "example"}
        exec(compile(found[1], str(PAGE), "exec"), page)  # noqa: S102 - an example of kwik's own handbook
        router = APIRouter()
        router.include_router(build_api_router())
        router.include_router(page["invitations_router"])
        async with serving(router, settings, session) as users:
            users._client.app.state.outbox = outbox
            yield users

    async def test_the_mail_has_the_link(
        self, users: IdentityAwareTestClient, user: User, admin_user: User, loguru_messages: list[str]
    ) -> None:
        """With it the user sets the password. The administrator does not see it."""
        response = await users.post_as(admin_user, f"{INVITATIONS}/{user.id}")

        assert said(response) == SENT
        (email,) = users._client.app.state.outbox.sent
        assert email.to == f"{user.name} <{EMAIL}>"
        token = email.text.rpartition("#token=")[2]
        assert not [each for each in loguru_messages if token in each]
        assert said(await use(users._client, token)) == DONE
        assert (await log_in(users._client, NEW)).status_code == HTTPStatus.OK

    async def test_a_mail_that_is_not_sent(
        self,
        users: IdentityAwareTestClient,
        user: User,
        admin_user: User,
        loguru_messages: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The answer does not say so, and the log does, without the link."""
        tried: list[Email] = []

        async def fail(email: Email) -> None:
            tried.append(email)
            raise MailError(FAILURE)

        monkeypatch.setattr(users._client.app.state.outbox, "send", fail)

        assert said(await users.post_as(admin_user, f"{INVITATIONS}/{user.id}")) == SENT

        (email,) = tried
        assert [each for each in loguru_messages if FAILURE in each]
        assert not [each for each in loguru_messages if email.text.rpartition("#token=")[2] in each]

    async def test_who_may_invite_whom(  # noqa: PLR0913, PLR0917
        self,
        users: IdentityAwareTestClient,
        user: User,
        other: User,
        admin_user: User,
        regular_user: User,
        role_factory: RoleFactory,
        session: KwikAsyncSession,
        admin_context: UserCtx,
    ) -> None:
        """It needs the permission to reset a password, and every permission of the account."""
        outbox = users._client.app.state.outbox
        assert (await users.post_as(regular_user, f"{INVITATIONS}/{user.id}")).status_code == HTTPStatus.FORBIDDEN

        role = await role_factory(name="helpers", permissions=[Permissions.password_reset])
        await crud_roles.assign_user(role=role, user=regular_user, context=admin_context)
        administrator = await session.get_one(User, admin_user.id)
        administrator.hashed_password = None
        await session.flush()
        answers = [await users.post_as(regular_user, f"{INVITATIONS}/{each.id}") for each in (admin_user, other, user)]
        assert [answer.status_code for answer in answers] == [
            HTTPStatus.FORBIDDEN,
            HTTPStatus.CONFLICT,
            HTTPStatus.ACCEPTED,
        ]
        assert len(outbox.sent) == 1
