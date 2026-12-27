"""The limit around every place where a route of kwik checks a password, and around the login of an application."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, Request
from fastapi.security import OAuth2PasswordRequestForm

import kwik._security_core as security_core
import kwik.api.endpoints.login as login_endpoints
from kwik.api.endpoints.users import update_my_password, update_myself, update_password
from kwik.auth import InMemoryLoginLimiter, LoginAttempt, limited_attempt, limiter
from kwik.crud import Context, crud_users
from kwik.exceptions import AuthenticationFailedError, TooManyRequestsError
from kwik.schemas import TokenPayload, UserPasswordChange, UserSelfUpdate
from kwik.security import verify_password
from tests.support import admin_headers_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx2

    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory

    type Guess = Callable[[str], Awaitable[httpx2.Response]]

EMAIL = "ada@example.com"
NEW_EMAIL = "lovelace@example.com"
UNKNOWN_EMAIL = "nobody@example.com"
ADDRESS = "192.0.2.1"
RIGHT = "the-right-password"
WRONG = "a-wrong-password"
NEW = "another-password"
# One byte more than bcrypt takes.
TOO_LONG = "x" * 73

FAILURES = 2
WAIT = 30
PREFIX = "/api/v1"

UNAUTHORIZED = HTTPStatus.UNAUTHORIZED
TOO_MANY_REQUESTS = HTTPStatus.TOO_MANY_REQUESTS


class NotingLimiter:
    """A limiter that notes what it is told, and answers what the test wants."""

    def __init__(self, answer: float | None = None) -> None:
        """Admit everybody, or tell everybody to wait."""
        self.answer = answer
        self.told: list[str] = []
        self.attempts: list[LoginAttempt] = []

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """Note the attempt."""
        self.told.append("admit")
        self.attempts.append(attempt)
        return self.answer

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Note a right password."""
        assert attempt is self.attempts[-1]
        self.told.append("succeeded")

    async def failed(self, attempt: LoginAttempt) -> None:
        """Note a wrong password."""
        assert attempt is self.attempts[-1]
        self.told.append("failed")


def request_to(login_limiter: object, client: tuple[str, int] | None = (ADDRESS, 1234)) -> Request:
    """Return a request of a client to an application with that limiter."""
    app = FastAPI()
    app.state.login_limiter = login_limiter
    return Request({"type": "http", "app": app, "client": client, "headers": []})


class TestLimitedAttempt:
    """What an application puts around a check of its own."""

    async def test_a_right_password(self) -> None:
        """The limiter is asked before the check and told after it, about who has asked from where."""
        noting = NotingLimiter()
        request = request_to(noting)

        async with limited_attempt(request, username=" Ada@Example.com"):
            noting.told.append("check")

        assert noting.told == ["admit", "check", "succeeded"]
        (attempt,) = noting.attempts
        assert attempt == LoginAttempt(username=" Ada@Example.com", address=ADDRESS, request=request, purpose="login")

    async def test_a_wrong_password(self) -> None:
        """The error goes to the client."""
        noting = NotingLimiter()
        with pytest.raises(AuthenticationFailedError):
            async with limited_attempt(request_to(noting), username=EMAIL, purpose="second-factor"):
                raise AuthenticationFailedError
        assert noting.told == ["admit", "failed"]
        assert noting.attempts[0].purpose == "second-factor"

    @pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError, KeyboardInterrupt, TimeoutError])
    async def test_a_check_that_did_not_end(self, error: type[BaseException]) -> None:
        """It was neither right nor wrong, and the limiter is told neither."""
        noting = NotingLimiter()
        with pytest.raises(error):
            async with limited_attempt(request_to(noting), username=EMAIL):
                raise error
        assert noting.told == ["admit"]

    @pytest.mark.parametrize(("answer", "seconds"), [(12.5, "13"), (0.0, "1"), (-3, "1")])
    async def test_whoever_has_to_wait(self, answer: float, seconds: str) -> None:
        """Every number is a wait, also zero, and nothing is checked."""
        noting = NotingLimiter(answer)
        with pytest.raises(TooManyRequestsError, match=r"^Too many attempts$") as refused:
            async with limited_attempt(request_to(noting), username=EMAIL):
                pytest.fail("the password was checked")
        assert refused.value.headers == {"Retry-After": seconds}
        assert noting.told == ["admit"]

    async def test_a_client_without_an_address(self) -> None:
        """As behind a unix socket."""
        noting = NotingLimiter()
        async with limited_attempt(request_to(noting, client=None), username=EMAIL):
            pass
        assert noting.attempts[0].address is None

    @pytest.mark.parametrize("request_", [None, request_to(None), Request({"type": "http", "app": FastAPI()})])
    async def test_without_a_limiter(self, request_: Request | None) -> None:
        """The block runs, and its errors come out."""
        ran = []
        async with limited_attempt(request_, username=EMAIL):
            ran.append(True)
        assert ran
        with pytest.raises(AuthenticationFailedError):
            async with limited_attempt(request_, username=EMAIL):
                raise AuthenticationFailedError


@pytest.fixture
async def user(user_factory: UserFactory) -> User:
    """Return a user whose password the tests know."""
    return await user_factory(name="ada", email=EMAIL, password=RIGHT)


@pytest.fixture
def password_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the passwords that were checked, also for accounts that do not exist."""
    checked: list[str] = []
    check = security_core.verify_password

    def noted_check(plain_password: str, hashed_password: str) -> bool:
        checked.append(plain_password)
        return check(plain_password, hashed_password)

    monkeypatch.setattr(security_core, "verify_password", noted_check)
    return checked


async def log_in(client: KwikClient, password: str, username: str = EMAIL) -> httpx2.Response:
    """Try a password at kwik's login."""
    return await client.post(f"{PREFIX}/login/access-token", data={"username": username, "password": password})


async def guess_at(route: str, client: KwikClient, user: User, admin: User) -> Guess:
    """Return what tries a password of `user` at one of the routes that check it."""
    own, of_admin = await admin_headers_for(client, user), await admin_headers_for(client, admin)
    user_id = user.id

    async def guess(password: str) -> httpx2.Response:
        change = {"old_password": password, "new_password": NEW}
        if route == "login":
            return await log_in(client, password)
        if route == "own password":
            return await client.put(f"{PREFIX}/users/me/password", json=change, headers=own)
        if route == "password":
            return await client.put(f"{PREFIX}/users/{user_id}/password", json=change, headers=of_admin)
        change = {"email": NEW_EMAIL, "current_password": password}
        return await client.put(f"{PREFIX}/users/me", json=change, headers=own)

    return guess


every_route = pytest.mark.parametrize(
    ("route", "refusal"),
    [
        ("login", UNAUTHORIZED),
        ("own password", UNAUTHORIZED),
        ("password", UNAUTHORIZED),
        ("email", HTTPStatus.FORBIDDEN),
    ],
)


class TestRoutes:
    """The routes of kwik that check a password."""

    @every_route
    async def test_after_two_wrong_passwords_nobody_checks_the_right_one(  # noqa: PLR0913, PLR0917
        self,
        route: str,
        refusal: HTTPStatus,
        client: KwikClient,
        user: User,
        admin_user: User,
        password_checks: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """It answers 429 with the seconds to wait, and works when they have passed."""
        now = 1000.0
        monkeypatch.setattr(limiter, "_now", lambda: now)
        client.app.state.login_limiter = InMemoryLoginLimiter(failures=FAILURES)
        guess = await guess_at(route, client, user, admin_user)

        wrong = [(await guess(WRONG)).status_code for _ in range(FAILURES)]
        password_checks.clear()
        refused = await guess(RIGHT)

        assert wrong == [refusal] * FAILURES
        assert refused.status_code == TOO_MANY_REQUESTS
        assert refused.headers["Retry-After"] == str(WAIT)
        assert refused.json() == {"detail": "Too many attempts"}
        assert password_checks == []
        now += WAIT
        assert (await guess(RIGHT)).status_code == HTTPStatus.OK

    @every_route
    async def test_a_password_that_bcrypt_cannot_check_does_not_count(
        self, route: str, refusal: HTTPStatus, client: KwikClient, user: User, admin_user: User
    ) -> None:
        """It cannot be right, and gets the answer of a wrong one."""
        client.app.state.login_limiter = noting = NotingLimiter()
        guess = await guess_at(route, client, user, admin_user)
        assert (await guess(TOO_LONG)).status_code == refusal
        assert noting.told == []

    async def test_a_password_that_is_no_text_does_not_count(self, client: KwikClient, user: User) -> None:
        """A form in UTF-7 can have half a character, which no hash is made of: such guesses would cost nothing."""
        client.app.state.login_limiter = noting = NotingLimiter()
        fields = {"username": user.email.encode(), "password": b"+2AA-"}
        parts = [
            b'--x\r\nContent-Disposition: form-data; name="%b"\r\n\r\n%b\r\n' % (name.encode(), value)
            for name, value in fields.items()
        ]
        response = await client.post(
            f"{PREFIX}/login/access-token",
            content=b"".join([*parts, b"--x--\r\n"]),
            headers={"Content-Type": "multipart/form-data; boundary=x; charset=utf-7"},
        )
        assert response.status_code == UNAUTHORIZED
        assert noting.told == []

    @every_route
    async def test_the_limiter_learns_how_it_has_ended(
        self, route: str, refusal: HTTPStatus, client: KwikClient, user: User, admin_user: User
    ) -> None:
        """One of the application may count only then."""
        client.app.state.login_limiter = noting = NotingLimiter()
        guess = await guess_at(route, client, user, admin_user)
        assert [(await guess(password)).status_code for password in (WRONG, RIGHT)] == [refusal, HTTPStatus.OK]
        assert noting.told == ["admit", "failed", "admit", "succeeded"]

    async def test_a_long_password_counts_where_the_application_checks_it(
        self, client: KwikClient, user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Another check than kwik's may take it, so it could be guessed."""

        async def authenticate(**_: object) -> User:
            raise AuthenticationFailedError

        assert user.email == EMAIL
        monkeypatch.setattr(crud_users, "authenticate", authenticate)
        client.app.state.login_limiter = InMemoryLoginLimiter(failures=FAILURES)
        statuses = [(await log_in(client, TOO_LONG)).status_code for _ in range(FAILURES + 1)]
        assert statuses == [UNAUTHORIZED] * FAILURES + [TOO_MANY_REQUESTS]

    async def test_an_unknown_account_is_counted_like_a_known_one(self, client: KwikClient, user: User) -> None:
        """So the answers do not tell which accounts exist."""
        client.app.state.login_limiter = InMemoryLoginLimiter(failures=FAILURES)
        known = [await log_in(client, WRONG, user.email) for _ in range(FAILURES + 1)]
        unknown = [await log_in(client, WRONG, UNKNOWN_EMAIL) for _ in range(FAILURES + 1)]
        assert [each.status_code for each in known] == [UNAUTHORIZED] * FAILURES + [TOO_MANY_REQUESTS]
        assert [(each.status_code, each.json()) for each in unknown] == [
            (each.status_code, each.json()) for each in known
        ]

    async def test_the_account_of_the_password_is_counted(
        self, client: KwikClient, user: User, admin_user: User
    ) -> None:
        """Not that of the administrator who changes the password of somebody else."""
        client.app.state.login_limiter = noting = NotingLimiter()
        for route in ("own password", "password", "email"):
            await (await guess_at(route, client, user, admin_user))(WRONG)
        assert [each.counted[2] for each in noting.attempts] == [EMAIL] * 3

    async def test_a_request_without_a_password_is_no_attempt(self, client: KwikClient, user: User) -> None:
        """Nor is one for a user who does not exist, or one that changes something else."""
        client.app.state.login_limiter = noting = NotingLimiter()
        headers = await admin_headers_for(client, user)
        without = await client.put(f"{PREFIX}/users/me", json={"email": NEW_EMAIL}, headers=headers)
        name = await client.put(f"{PREFIX}/users/me", json={"name": "Ada"}, headers=headers)
        assert (without.status_code, name.status_code) == (HTTPStatus.FORBIDDEN, HTTPStatus.OK)
        assert noting.told == []

    async def test_the_password_of_nobody_is_no_attempt(self, client: KwikClient, admin_user: User) -> None:
        """There is no account to count for."""
        client.app.state.login_limiter = noting = NotingLimiter()
        nobody = 2_000_000
        change = {"old_password": WRONG, "new_password": NEW}
        headers = await admin_headers_for(client, admin_user)
        response = await client.put(f"{PREFIX}/users/{nobody}/password", json=change, headers=headers)
        assert response.status_code == HTTPStatus.NOT_FOUND
        assert noting.told == []

    async def test_a_login_that_is_checked_twice_is_one_attempt(
        self, client: KwikClient, user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As when somebody changes the account while its password is checked."""
        client.app.state.login_limiter = noting = NotingLimiter()
        opened = login_endpoints._open_session_after_check
        calls: list[int] = []

        async def changed_once(checked: User, **of: object) -> object:
            calls.append(checked.id)
            if len(calls) == 1:
                raise login_endpoints._AccountChangedError(reason="changed", user_id=checked.id)
            return await opened(checked, **of)  # type: ignore[arg-type]

        monkeypatch.setattr(login_endpoints, "_open_session_after_check", changed_once)
        assert (await log_in(client, RIGHT)).status_code == HTTPStatus.OK
        assert calls == [user.id] * 2
        assert noting.told == ["admit", "succeeded"]


async def test_a_hundred_guesses_at_the_same_moment(concurrent_client: KwikClient, password_checks: list[str]) -> None:
    """As many are checked as one after the other, since each counts before its password is checked."""
    failures, guesses = 5, 100
    concurrent_client.app.state.login_limiter = InMemoryLoginLimiter(failures=failures)
    responses = await asyncio.gather(*(log_in(concurrent_client, WRONG) for _ in range(guesses)))
    statuses = [response.status_code for response in responses]
    assert statuses.count(UNAUTHORIZED) == failures
    assert statuses.count(TOO_MANY_REQUESTS) == guesses - failures
    assert password_checks == [WRONG] * failures


class TestWithoutALimiter:
    """An application that asks for no limit."""

    async def test_the_functions_can_be_called_as_before(
        self, session: KwikAsyncSession, user: User, settings: BaseKwikSettings
    ) -> None:
        """Without a request, by a route of the application."""
        context = Context(session=session, user=user)
        token = TokenPayload(sub=user.id, kwik_impersonate="")
        change = UserPasswordChange(old_password=RIGHT, new_password=NEW)
        await update_my_password(user, change, context, token, None)
        change = UserPasswordChange(old_password=NEW, new_password=RIGHT)
        await update_password(user.id, change, context, token, None)
        updated = await update_myself(user, UserSelfUpdate(email=NEW_EMAIL, current_password=RIGHT), context)
        form = OAuth2PasswordRequestForm(username=NEW_EMAIL, password=RIGHT)
        logged_in = await login_endpoints.login_access_token(form, settings, Context(session=session, user=None), None)
        assert updated.email == NEW_EMAIL
        assert verify_password(RIGHT, updated.hashed_password)
        assert logged_in.access_token

    @pytest.mark.parametrize(
        ("route", "statements"), [("login", 3), ("own password", 4), ("password", 6), ("email", 4)]
    )
    async def test_no_statement_is_added(  # noqa: PLR0913, PLR0917
        self,
        route: str,
        statements: int,
        client: KwikClient,
        user: User,
        admin_user: User,
        count_statements: Callable[[], int],
    ) -> None:
        """The routes send what they sent in kwik 2.3."""
        guess = await guess_at(route, client, user, admin_user)
        before = count_statements()
        assert (await guess(RIGHT)).status_code == HTTPStatus.OK
        assert count_statements() - before == statements
