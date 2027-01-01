"""The two routes for a forgotten password, which an application gets when it says how to send the link."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi import APIRouter
from sqlalchemy.orm import DeclarativeBase

from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import (
    InMemoryLoginLimiter,
    LoginAttempt,
    LoginLimitColumns,
    PasswordReset,
    PasswordResetLimiters,
    SqlLoginLimiter,
    limiter,
)
from kwik.crud import Context, crud_users
from kwik.routers import route_access
from kwik.security import generate_password_reset_token, verify_password_reset_token
from kwik.testing.query_counting import captured_statements
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory
    from tests.app_models import User

PREFIX = "/api/v1/login"
ASK = f"{PREFIX}/request-password-reset"
CHECK = f"{PREFIX}/check-reset-token"
RESET = f"{PREFIX}/reset-password"
LOGIN = f"{PREFIX}/access-token"
ANSWER = {"msg": "If the account exists, a message with a link is on its way"}

EMAIL = "ada@example.com"
OTHER_EMAIL = "grace@example.com"
INACTIVE_EMAIL = "inactive-user@example.com"
UNKNOWN_EMAIL = "nobody@example.com"
ADDRESS = "192.0.2.1"
RIGHT = "the-right-password"
NEW = "another-password"

MAILS = 3
REQUESTS = 10
FIRST_WAIT_OF_MAILS = 300
WAIT_OF_REQUESTS = 360


class LimitBase(DeclarativeBase):
    """The base of the table below, which only the databases of these tests have."""


class LimitRow(LoginLimitColumns, LimitBase):
    """The counts, as an application declares them."""

    __tablename__ = "kwik_test_reset_limits"


class NotingLimiter:
    """A limiter that notes what it is told, and answers what the test wants."""

    def __init__(self, answer: float | None = None) -> None:
        """Admit everybody, or tell everybody to wait."""
        self.answer = answer
        self.asked: list[LoginAttempt] = []
        self.cleared: list[LoginAttempt] = []

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """Note the attempt."""
        self.asked.append(attempt)
        return self.answer

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Note who may try again."""
        self.cleared.append(attempt)

    async def failed(self, attempt: LoginAttempt) -> None:
        """Do nothing."""


async def send_nothing(reset: PasswordReset) -> None:
    """Stand for the function of the application, which each test replaces."""


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application that sends links."""
    return Kwik(settings=settings, api_router=build_api_router(), send_password_reset=send_nothing)


@pytest.fixture
def sent(client: KwikClient) -> list[PasswordReset]:
    """Return what the application was given to send, with limiters that have counted nothing."""
    sent: list[PasswordReset] = []

    async def send(reset: PasswordReset) -> None:
        sent.append(reset)

    client.app.state.send_password_reset = send
    client.app.state.password_reset_limiters = PasswordResetLimiters()
    return sent


@pytest.fixture
async def user(user_factory: UserFactory) -> User:
    """Return an active user."""
    return await user_factory(name="ada", email=EMAIL, password=RIGHT)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Return what lets time pass for the limiters in memory."""
    now = 1000.0

    def pass_by(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(limiter, "_now", lambda: now)
    return pass_by


async def ask(client: KwikClient, email: str = EMAIL, address: str = ADDRESS) -> httpx2.Response:
    """Ask for a link from an address."""
    transport = httpx2.ASGITransport(app=client.app, client=(address, 1234))
    async with httpx2.AsyncClient(transport=transport, base_url="http://app") as from_address:
        return await from_address.post(ASK, json={"email": email})


class TestRoutes:
    """The routes are there when the application can send a link."""

    def test_without_the_function_there_are_none(self, settings: BaseKwikSettings) -> None:
        """An application that has not asked for them has the routes of before."""
        app = Kwik(settings=settings, api_router=build_api_router()).app
        assert not {ASK, CHECK} & app.openapi()["paths"].keys()
        assert not {ASK, CHECK} & {row.path for row in route_access(app)}

    def test_with_it_everybody_may_call_them(self, settings: BaseKwikSettings) -> None:
        """They ask nobody who they are, and an application that declares its access starts."""
        app = Kwik(
            settings=settings,
            api_router=build_api_router(),
            send_password_reset=send_nothing,
            require_declared_access=True,
        ).app
        assert {ASK, CHECK} <= app.openapi()["paths"].keys()
        assert {row.path: row.requires for row in route_access(app) if row.path in {ASK, CHECK}} == {
            ASK: "public",
            CHECK: "public",
        }

    async def test_a_route_of_the_application_wins(self, settings: BaseKwikSettings) -> None:
        """Also in the OpenAPI document."""
        router = APIRouter()

        @router.post("/login/check-reset-token", summary="Own")
        async def own() -> str:
            return "own"

        app = Kwik(settings=settings, api_router=router, send_password_reset=send_nothing).app
        transport = httpx2.ASGITransport(app=app)
        async with running(app), httpx2.AsyncClient(transport=transport, base_url="http://app") as client:
            assert (await client.post(CHECK)).json() == "own"
        paths = app.openapi()["paths"]
        assert paths[CHECK]["post"]["summary"] == "Own"
        assert ASK in paths


class TestRequest:
    """`POST /login/request-password-reset`."""

    async def test_the_application_gets_what_the_link_needs(
        self, client: KwikClient, user: User, sent: list[PasswordReset], session: KwikAsyncSession
    ) -> None:
        """A token that works until the time that comes with it."""
        settings: BaseKwikSettings = client.app.state.settings
        began = datetime.now(UTC)
        response = await ask(client)

        assert (response.status_code, response.json()) == (HTTPStatus.OK, ANSWER)
        (reset,) = sent
        context = Context(session=session, user=None)
        assert await verify_password_reset_token(reset.token, settings=settings, context=context) == EMAIL
        assert reset.user.id == user.id
        assert reset.settings is settings
        assert reset.request.url.path == ASK
        lasts = timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)
        assert began + lasts <= reset.expires_at <= datetime.now(UTC) + lasts
        assert reset.token not in repr(reset)

    @pytest.mark.usefixtures("inactive_user", "user")
    async def test_nothing_tells_which_accounts_exist(
        self, client: KwikClient, sent: list[PasswordReset], session: KwikAsyncSession
    ) -> None:
        """An active, an inactive and an unknown one get the same answer after the same statements."""
        answers = []
        for email in (EMAIL, INACTIVE_EMAIL, UNKNOWN_EMAIL):
            with captured_statements(session.get_bind()) as statements:
                response = await ask(client, email)
            answers.append((response.status_code, response.content, response.headers.multi_items(), [*statements]))
        assert answers[0] == answers[1] == answers[2]
        assert [reset.user.email for reset in sent] == [EMAIL]

    @pytest.mark.usefixtures("user")
    async def test_an_account_without_a_password_gets_no_link(
        self,
        client: KwikClient,
        sent: list[PasswordReset],
        session: KwikAsyncSession,
        loguru_messages: list[str],
    ) -> None:
        """There is none to forget. The client gets the usual answer, and no mail is counted or missed."""
        values = {"name": "Grace", "surname": "Hopper", "email": OTHER_EMAIL}
        await crud_users.create_from_values(values=values, context=Context(session=session, user=None))
        noting = NotingLimiter()
        client.app.state.password_reset_limiters = PasswordResetLimiters(account=noting)
        answers = []
        for email in (EMAIL, OTHER_EMAIL):
            with captured_statements(session.get_bind()) as statements:
                response = await ask(client, email)
            answers.append((response.status_code, response.content, response.headers.multi_items(), [*statements]))
        assert answers[0] == answers[1]
        assert [reset.user.email for reset in sent] == [EMAIL]
        assert [attempt.username for attempt in noting.asked] == [str(reset.user.id) for reset in sent]
        assert not [message for message in loguru_messages if "was not sent" in message]

    @pytest.mark.usefixtures("user")
    async def test_the_link_is_sent_after_the_answer(self, client: KwikClient) -> None:
        """So the time of the answer does not tell whether there is something to send."""
        happened: list[str] = []

        async def send(_: PasswordReset) -> None:
            happened.append("sent")

        async def app(scope: dict, receive: Callable, send: Callable[[dict], Awaitable[None]]) -> None:
            async def noted(message: dict) -> None:
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    happened.append("answered")

            await client.app(scope, receive, noted)

        client.app.state.send_password_reset = send
        client.app.state.password_reset_limiters = PasswordResetLimiters()
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://app") as asking:
            assert (await asking.post(ASK, json={"email": EMAIL})).status_code == HTTPStatus.OK
        assert happened == ["answered", "sent"]

    @pytest.mark.usefixtures("user", "sent")
    async def test_an_error_is_only_logged(self, client: KwikClient, loguru_messages: list[str]) -> None:
        """The client has its answer, and the log does not say whose link it was."""

        async def fail(_: PasswordReset) -> None:
            msg = "the mail server is on fire"
            raise RuntimeError(msg)

        client.app.state.send_password_reset = fail
        assert (await ask(client)).json() == ANSWER
        (message,) = (message for message in loguru_messages if "on fire" in message)
        assert "ERROR" in message
        assert EMAIL not in "".join(loguru_messages)

    async def test_what_is_no_email(self, client: KwikClient, sent: list[PasswordReset]) -> None:
        """It is refused as everywhere."""
        assert (await ask(client, "ada")).status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert sent == []


@pytest.mark.usefixtures("user")
class TestLimits:
    """There are always two limits: one for the account that gets the mail, one for the address that asks."""

    async def test_an_account_gets_three_mails(
        self, client: KwikClient, sent: list[PasswordReset], clock: Callable[[float], None]
    ) -> None:
        """From wherever they were asked for; then one after five minutes, and the next after ten."""
        answers = [await ask(client, address=f"192.0.2.{number}") for number in range(5)]
        assert [answer.json() for answer in answers] == [ANSWER] * 5
        assert len(sent) == MAILS
        clock(FIRST_WAIT_OF_MAILS)
        for number in range(2):
            await ask(client, address=f"192.0.2.{number}")
        assert len(sent) == MAILS + 1

    async def test_another_spelling_does_not_use_up_the_mails(
        self, client: KwikClient, sent: list[PasswordReset]
    ) -> None:
        """Nobody gets a mail for it, since the login does not know it either."""
        for number in range(MAILS):
            await ask(client, "Ada@example.com", address=f"192.0.2.{number}")
        assert sent == []
        await ask(client)
        assert len(sent) == 1

    @pytest.mark.parametrize("email", [EMAIL, UNKNOWN_EMAIL])
    async def test_an_address_may_ask_ten_times(
        self, client: KwikClient, sent: list[PasswordReset], clock: Callable[[float], None], email: str
    ) -> None:
        """For whatever account; then once every six minutes."""
        for number in range(REQUESTS):
            assert (await ask(client, f"{number}@example.com")).status_code == HTTPStatus.OK
        refused = await ask(client, email)
        assert refused.status_code == HTTPStatus.TOO_MANY_REQUESTS
        assert refused.headers["Retry-After"] == str(WAIT_OF_REQUESTS)
        assert refused.json() == {"detail": "Too many requests"}
        assert sent == []
        assert (await ask(client, email, address="192.0.2.2")).status_code == HTTPStatus.OK
        for _ in range(2):
            clock(WAIT_OF_REQUESTS)
            assert (await ask(client, email)).status_code == HTTPStatus.OK
        assert (await ask(client, email)).headers["Retry-After"] == str(WAIT_OF_REQUESTS)

    async def test_the_application_can_bring_its_own(
        self, client: KwikClient, sent: list[PasswordReset], user: User
    ) -> None:
        """Each gets one attempt, with a purpose of its own, so one object can serve as both."""
        address, account = NotingLimiter(), NotingLimiter(answer=60)
        client.app.state.password_reset_limiters = PasswordResetLimiters(address=address, account=account)
        assert (await ask(client)).json() == ANSWER
        assert sent == []
        (asked,), (mailed,) = address.asked, account.asked
        assert (asked.purpose, asked.username, asked.address) == ("password-reset", "", ADDRESS)
        assert (mailed.purpose, mailed.username, mailed.address) == ("password-reset-mail", str(user.id), None)
        assert asked.request is not None
        assert mailed.request is not None

    @pytest.mark.usefixtures("inactive_user")
    async def test_a_table_does_not_tell_which_accounts_exist(
        self, client: KwikClient, sent: list[PasswordReset], session: KwikAsyncSession
    ) -> None:
        """The mails of the account are counted after the answer."""
        await (await session.connection()).run_sync(LimitBase.metadata.create_all)
        client.app.state.password_reset_limiters = PasswordResetLimiters(
            address=SqlLoginLimiter(LimitRow, failures=REQUESTS), account=SqlLoginLimiter(LimitRow, failures=MAILS)
        )
        before_the_answer = []

        async def app(scope: dict, receive: Callable, send: Callable[[dict], Awaitable[None]]) -> None:
            with captured_statements(session.get_bind()) as statements:

                async def noted(message: dict) -> None:
                    if message["type"] == "http.response.start":
                        before_the_answer.append([*statements])
                    await send(message)

                await client.app(scope, receive, noted)

        # The first one also looks for rows to delete.
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://app") as asking:
            for email in (OTHER_EMAIL, EMAIL, INACTIVE_EMAIL, UNKNOWN_EMAIL):
                await asking.post(ASK, json={"email": email})
        assert before_the_answer[1] == before_the_answer[2] == before_the_answer[3] != []
        assert len(sent) == 1


class TestCheck:
    """`POST /login/check-reset-token`, for the page behind the link."""

    async def test_a_link_works_until_the_password_changes(
        self, client: KwikClient, user: User, settings: BaseKwikSettings
    ) -> None:
        """To ask changes nothing, so the token still works afterwards."""
        token = generate_password_reset_token(email=EMAIL, settings=settings, password_hash=user.hashed_password)
        answers = [(await client.post(CHECK, json={"token": token})).json() for _ in range(2)]
        reset = await client.post(RESET, json={"token": token, "password": NEW})
        assert answers == [{"valid": True}] * 2
        assert reset.status_code == HTTPStatus.OK
        assert (await client.post(CHECK, json={"token": token})).json() == {"valid": False}

    async def test_a_link_that_is_dead(self, client: KwikClient, user: User, settings: BaseKwikSettings) -> None:
        """One that has expired, and what is no token."""
        over = settings.model_copy(update={"PASSWORD_RESET_TOKEN_EXPIRE_MINUTES": -1})
        expired = generate_password_reset_token(email=EMAIL, settings=over, password_hash=user.hashed_password)
        answers = [await client.post(CHECK, json={"token": token}) for token in (expired, "no token", "")]
        assert [answer.json() for answer in answers] == [{"valid": False}] * 3
        assert {answer.status_code for answer in answers} == {HTTPStatus.OK}


class TestLoginLimit:
    """A new password works at once, also after five wrong ones."""

    async def test_a_reset_clears_the_count(self, client: KwikClient, user: User, settings: BaseKwikSettings) -> None:
        """That of the account at the address from which the reset comes."""
        client.app.state.login_limiter = InMemoryLoginLimiter(failures=1)
        token = generate_password_reset_token(email=EMAIL, settings=settings, password_hash=user.hashed_password)

        async def log_in(password: str) -> int:
            return (await client.post(LOGIN, data={"username": EMAIL, "password": password})).status_code

        before = [await log_in("wrong"), await log_in(RIGHT)]
        assert before == [HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS]
        await client.post(RESET, json={"token": token, "password": NEW})
        assert await log_in(NEW) == HTTPStatus.OK

    async def test_whoever_has_used_a_link_can_ask_for_another(
        self, client: KwikClient, user: User, sent: list[PasswordReset]
    ) -> None:
        """The new password has ended all links that were sent before."""
        await ask(client)
        account = client.app.state.password_reset_limiters.account
        for _ in range(2 * MAILS):
            await ask(client)
        assert len(sent) == MAILS
        assert (await client.post(RESET, json={"token": sent[0].token, "password": NEW})).status_code == HTTPStatus.OK
        await ask(client)
        assert [reset.user.id for reset in sent] == [user.id] * (MAILS + 1)
        assert client.app.state.password_reset_limiters.account is account

    async def test_a_token_that_does_not_work_clears_nothing(self, client: KwikClient) -> None:
        """Whoever has none has proved nothing."""
        client.app.state.login_limiter = noting = NotingLimiter()
        response = await client.post(RESET, json={"token": "no token", "password": NEW})
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert noting.cleared == []


class TestArguments:
    """What an application passes to kwik."""

    def test_they_are_on_the_state(self, settings: BaseKwikSettings) -> None:
        """Two applications do not share their counts."""
        first, second = (
            Kwik(settings=settings, api_router=APIRouter(), send_password_reset=send_nothing).app for _ in range(2)
        )
        assert first.state.send_password_reset is send_nothing
        assert first.state.password_reset_limiters.address is not second.state.password_reset_limiters.address
        own = PasswordResetLimiters(account=NotingLimiter())
        app = Kwik(
            settings=settings, api_router=APIRouter(), send_password_reset=send_nothing, password_reset_limiters=own
        ).app
        assert app.state.password_reset_limiters is own

    def test_what_sends_the_link_is_a_coroutine_function(self, settings: BaseKwikSettings) -> None:
        """Another one would send nothing, and nobody would know."""
        with pytest.raises(TypeError, match=r"^send_password_reset must be a coroutine function \(async def\), and "):
            Kwik(settings=settings, api_router=APIRouter(), send_password_reset=print)  # type: ignore[arg-type]

    def test_limiters_without_a_link(self, settings: BaseKwikSettings) -> None:
        """They would limit nothing."""
        with pytest.raises(ValueError, match=r"^password_reset_limiters needs send_password_reset"):
            Kwik(settings=settings, api_router=APIRouter(), password_reset_limiters=PasswordResetLimiters())

    @pytest.mark.parametrize("name", ["address", "account"])
    def test_what_is_no_limiter(self, name: str) -> None:
        """It is refused where it is written."""
        with pytest.raises(TypeError, match=f"^{name} must be a limiter whose methods are coroutine functions"):
            PasswordResetLimiters(**{name: InMemoryLoginLimiter})  # type: ignore[arg-type]


async def test_the_user_is_the_one_of_the_application(
    client: KwikClient, user: User, sent: list[PasswordReset], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account is looked up as the login does it, also where the application has replaced the method."""

    async def by_any_spelling(*, email: str, context: Context) -> User | None:
        assert context.user is None
        return user if email.lower() == EMAIL else None

    monkeypatch.setattr(crud_users, "get_by_email", by_any_spelling)
    await ask(client, "ADA@example.com")
    assert [reset.user for reset in sent] == [user]
