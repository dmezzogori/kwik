"""Tests of the rule that slows down the guessing of passwords, of what counts together, and of the count in memory."""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter

from kwik.applications import Kwik
from kwik.auth import InMemoryLoginLimiter, LoginAttempt, LoginLimiter, limiter
from kwik.auth.limiter import _LIMITER_METHODS, _Rule
from kwik.exceptions import TooManyRequestsError

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

EMAIL = "ada@example.com"
OTHER_EMAIL = "grace@example.com"
ADDRESS = "192.0.2.1"
OTHER_ADDRESS = "192.0.2.2"

FAILURES = 5
WAIT = 30
LONGEST_WAIT = 900
MINUTE = 60
HOUR = 3600
DAY = 24 * HOUR


class Clock:
    """The clock of the limiter, which a test moves."""

    def __init__(self) -> None:
        """Start at some time."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Return the time."""
        return self.now

    def pass_by(self, seconds: float) -> None:
        """Let time pass."""
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Give the limiter a clock that stands still until the test moves it."""
    clock = Clock()
    monkeypatch.setattr(limiter, "_now", clock)
    return clock


def attempt(username: str = EMAIL, address: str | None = ADDRESS, purpose: str = "login") -> LoginAttempt:
    """Return an attempt of somebody at one address."""
    return LoginAttempt(username=username, address=address, purpose=purpose)


async def admitted(login_limiter: LoginLimiter, *attempts: LoginAttempt) -> list[float | None]:
    """Ask for each attempt in turn."""
    return [await login_limiter.admit(each) for each in attempts]


async def fail(login_limiter: LoginLimiter, times: int = FAILURES, **of: str | None) -> None:
    """Let attempts fail that are all admitted."""
    for _ in range(times):
        each = attempt(**of)
        assert await login_limiter.admit(each) is None
        await login_limiter.failed(each)


class TestRule:
    """How long to wait after a number of failures."""

    def test_the_wait_doubles_up_to_the_longest(self) -> None:
        """Nothing below five failures, then 30 seconds that double up to 15 minutes."""
        rule = _Rule(FAILURES, WAIT, LONGEST_WAIT)
        waits = [rule.wait_after(count) for count in range(1, 12)]
        assert waits == [0, 0, 0, 0, 30, 60, 120, 240, 480, 900, 900]

    def test_a_high_count_does_not_overflow(self) -> None:
        """Ten thousand failures wait as long as ten."""
        many = 10_000
        assert _Rule(FAILURES, WAIT, LONGEST_WAIT).wait_after(many) == LONGEST_WAIT

    @pytest.mark.parametrize(
        ("numbers", "name"),
        [
            ({"failures": 0}, "failures"),
            ({"wait": 0}, "wait"),
            ({"wait": float("nan")}, "wait"),
            ({"wait": 10, "longest_wait": 9}, "longest_wait"),
        ],
    )
    def test_numbers_that_make_no_rule(self, numbers: dict[str, float], name: str) -> None:
        """They are refused where they are written, with the name of the argument."""
        with pytest.raises(ValueError, match=f"^{name} "):
            InMemoryLoginLimiter(**numbers)  # type: ignore[arg-type]


class TestAttempt:
    """What of an attempt is counted together."""

    @pytest.mark.parametrize("username", ["Ada@Example.com ", " ADA@EXAMPLE.COM", EMAIL])
    def test_the_spelling_of_the_account(self, username: str) -> None:
        """Upper and lower case and spaces around are one account."""
        assert attempt(username=username).counted == ("login", ADDRESS, EMAIL)

    @pytest.mark.parametrize(
        ("address", "network"),
        [
            ("2001:db8:1:2::1", "2001:db8:1:2::"),
            ("2001:db8:1:2:ffff::9", "2001:db8:1:2::"),
            ("2001:DB8:1:3::1", "2001:db8:1:3::"),
            ("fe80::1%eth0", "fe80::"),
            ("::ffff:192.0.2.1", "192.0.2.1"),
            ("192.0.2.1", "192.0.2.1"),
            ("testclient", "testclient"),
            ("", ""),
            (None, ""),
        ],
    )
    def test_the_network_of_the_client(self, address: str | None, network: str) -> None:
        """An IPv6 client has a whole /64, and what is no address stands for itself."""
        assert attempt(address=address).counted == ("login", network, EMAIL)

    def test_the_purpose(self) -> None:
        """A code is counted apart from a password."""
        assert attempt(purpose="second-factor").counted == ("second-factor", ADDRESS, EMAIL)

    def test_who_it_was_is_not_in_the_text(self) -> None:
        """A log that prints an attempt does not get the email or the address."""
        text = repr(attempt())
        assert EMAIL not in text
        assert ADDRESS not in text
        assert "login" in text


class TestInMemoryLoginLimiter:
    """The count in the memory of a worker."""

    @pytest.fixture
    def login_limiter(self, clock: Clock) -> InMemoryLoginLimiter:  # noqa: ARG002
        """Return a limiter that has counted nothing."""
        return InMemoryLoginLimiter()

    async def test_the_fifth_failure_starts_a_wait(self, login_limiter: InMemoryLoginLimiter) -> None:
        """Five attempts are free, and the next has to wait half a minute."""
        assert await admitted(login_limiter, *[attempt()] * 6) == [None] * FAILURES + [WAIT]

    async def test_attempts_during_the_wait_do_not_lengthen_it(
        self, login_limiter: InMemoryLoginLimiter, clock: Clock
    ) -> None:
        """The wait ends when it was to end, however often somebody tries."""
        await fail(login_limiter)
        clock.pass_by(10)
        assert await admitted(login_limiter, *[attempt()] * 20) == [WAIT - 10] * 20
        clock.pass_by(WAIT - 10)
        assert await login_limiter.admit(attempt()) is None

    async def test_after_the_wait_one_more_is_admitted(self, login_limiter: InMemoryLoginLimiter, clock: Clock) -> None:
        """The one after it waits twice as long."""
        await fail(login_limiter)
        clock.pass_by(WAIT)
        assert await admitted(login_limiter, attempt(), attempt()) == [None, 2 * WAIT]

    async def test_a_right_password_clears_the_count(self, login_limiter: InMemoryLoginLimiter, clock: Clock) -> None:
        """The next failure is the first one again, before the wait and after it."""
        await fail(login_limiter, FAILURES - 1)
        await login_limiter.succeeded(attempt())
        await fail(login_limiter)
        clock.pass_by(WAIT)
        assert await login_limiter.admit(attempt()) is None
        await login_limiter.succeeded(attempt())
        await fail(login_limiter)
        assert await login_limiter.admit(attempt()) == WAIT

    async def test_an_attempt_counts_before_it_has_failed(self, login_limiter: InMemoryLoginLimiter) -> None:
        """Saying that it failed adds nothing."""
        for _ in range(FAILURES - 1):
            await login_limiter.admit(attempt())
        await login_limiter.failed(attempt())
        assert await admitted(login_limiter, attempt(), attempt()) == [None, WAIT]

    @pytest.mark.parametrize(
        "other",
        [{"username": OTHER_EMAIL}, {"address": OTHER_ADDRESS}, {"address": None}, {"purpose": "second-factor"}],
    )
    async def test_nobody_else_waits(self, login_limiter: InMemoryLoginLimiter, other: dict[str, str | None]) -> None:
        """Another account, address or purpose has a count of its own."""
        await fail(login_limiter)
        assert await login_limiter.admit(attempt(**other)) is None

    async def test_a_few_failures_are_forgotten_after_an_hour(
        self, login_limiter: InMemoryLoginLimiter, clock: Clock
    ) -> None:
        """The hour begins with the last attempt."""
        await fail(login_limiter, 1)
        clock.pass_by(HOUR - 1)
        await fail(login_limiter, FAILURES - 2)
        clock.pass_by(HOUR + 1)
        await fail(login_limiter)
        assert await login_limiter.admit(attempt()) == WAIT

    async def test_a_few_failures_last_for_an_hour(self, login_limiter: InMemoryLoginLimiter, clock: Clock) -> None:
        """Until then the count goes on."""
        await fail(login_limiter, FAILURES - 1)
        clock.pass_by(HOUR - 1)
        assert await admitted(login_limiter, attempt(), attempt()) == [None, WAIT]

    async def test_a_wait_is_forgotten_after_a_day(self, login_limiter: InMemoryLoginLimiter, clock: Clock) -> None:
        """Until then the next failure doubles the wait."""
        await fail(login_limiter)
        clock.pass_by(DAY - 1)
        assert await admitted(login_limiter, attempt(), attempt()) == [None, 2 * WAIT]
        clock.pass_by(DAY + 1)
        await fail(login_limiter)
        assert await login_limiter.admit(attempt()) == WAIT

    async def test_a_wait_of_more_than_a_day_lasts(self, clock: Clock) -> None:
        """Nothing is forgotten before its wait has ended."""
        two_days = 2 * DAY
        login_limiter = InMemoryLoginLimiter(failures=1, wait=two_days, longest_wait=two_days)
        await fail(login_limiter, 1)
        clock.pass_by(DAY + 1)
        assert await login_limiter.admit(attempt()) == DAY - 1

    async def test_the_start_of_a_wait_is_logged(
        self, login_limiter: InMemoryLoginLimiter, clock: Clock, loguru_messages: list[str]
    ) -> None:
        """One line with the count and a mark of the account, without the email and the address."""
        await fail(login_limiter)
        await admitted(login_limiter, *[attempt()] * 3)
        clock.pass_by(WAIT)
        await fail(login_limiter, 1)
        first, second = loguru_messages
        assert "Attempt 5 " in first
        assert "30 seconds" in first
        assert "Attempt 6 " in second
        assert EMAIL not in first
        assert ADDRESS not in first

    async def test_a_login_without_an_address_is_logged_once(
        self, login_limiter: InMemoryLoginLimiter, loguru_messages: list[str]
    ) -> None:
        """Then the limit counts for the account alone, and anybody can block it."""
        await login_limiter.admit(attempt(address=None, purpose="mail"))
        assert loguru_messages == []
        await admitted(login_limiter, *[attempt(address=None)] * 3)
        (message,) = loguru_messages
        assert "no address" in message


class TestBound:
    """The memory that the count may take."""

    @pytest.fixture
    def login_limiter(self, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> InMemoryLoginLimiter:  # noqa: ARG002
        """Return a limiter with room for three."""
        monkeypatch.setattr(limiter, "_MAX_ENTRIES", 3)
        return InMemoryLoginLimiter()

    async def test_a_flood_does_not_end_a_wait(self, login_limiter: InMemoryLoginLimiter) -> None:
        """Attempts for any number of other names leave it alone."""
        await fail(login_limiter)
        for number in range(100):
            await login_limiter.admit(attempt(username=f"{number}@example.com"))
        assert await login_limiter.admit(attempt()) == WAIT

    async def test_the_oldest_goes_first(self, login_limiter: InMemoryLoginLimiter) -> None:
        """The one that has not been used for the longest time, not the one that came first."""
        for name in "abc":
            await fail(login_limiter, FAILURES - 2, username=name)
        await fail(login_limiter, 1, username="a")
        await fail(login_limiter, 1, username="d")
        assert await admitted(login_limiter, *[attempt(username="a")] * 2) == [None, WAIT]
        assert await admitted(login_limiter, *[attempt(username="b")] * 5) == [None] * FAILURES

    async def test_when_all_have_failed_the_wait_that_ended_first_goes(
        self, login_limiter: InMemoryLoginLimiter, clock: Clock
    ) -> None:
        """A long wait stays, although it began before the short ones."""
        await fail(login_limiter, username="long")
        clock.pass_by(WAIT)
        await fail(login_limiter, 1, username="long")
        await fail(login_limiter, username="short")
        await fail(login_limiter, username="shorter")
        await fail(login_limiter, 1, username="new")
        assert await login_limiter.admit(attempt(username="long")) == 2 * WAIT
        assert await login_limiter.admit(attempt(username="shorter")) == WAIT
        assert await login_limiter.admit(attempt(username="short")) is None

    async def test_what_is_forgotten_makes_room(self, login_limiter: InMemoryLoginLimiter, clock: Clock) -> None:
        """Waits of last week do not push out the count of today."""
        for name in "abc":
            await fail(login_limiter, username=name)
        clock.pass_by(DAY + 1)
        await fail(login_limiter, FAILURES - 1)
        await fail(login_limiter, 1, username="other")
        assert await admitted(login_limiter, attempt(), attempt()) == [None, WAIT]


class TestTooManyRequestsError:
    """The answer to an attempt during a wait."""

    @pytest.mark.parametrize(
        ("retry_after", "header"), [(30, "30"), (29.2, "30"), (0.0, "1"), (-1.0, "1"), (0.001, "1")]
    )
    def test_the_header_has_whole_seconds(self, retry_after: float, header: str) -> None:
        """They are rounded up, so that a client that waits as long is not refused again."""
        error = TooManyRequestsError(retry_after)
        assert error.status_code == HTTPStatus.TOO_MANY_REQUESTS
        assert error.headers == {"Retry-After": header}
        assert error.detail == "Too many requests"

    def test_the_text_can_be_another(self) -> None:
        """As every error of kwik."""
        assert str(TooManyRequestsError(1, "Too many attempts")) == "Too many attempts"


class WithoutFailed:
    """A limiter that lacks a method."""

    async def admit(self, attempt: LoginAttempt) -> None:
        """Admit everybody."""

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Do nothing."""


class SyncLimiter(InMemoryLoginLimiter):
    """A limiter whose answer cannot be awaited."""

    def admit(self, attempt: LoginAttempt) -> None:  # type: ignore[override]
        """Admit everybody."""


class OnlyAProtocol(LoginLimiter):
    """A limiter that has written no method."""


class TestArgument:
    """The limiter that an application passes to kwik."""

    def test_it_is_on_the_state(self, settings: BaseKwikSettings) -> None:
        """An application reads it there, and may replace it."""
        login_limiter = InMemoryLoginLimiter()
        limited = Kwik(settings=settings, api_router=APIRouter(), login_limiter=login_limiter).app
        assert limited.state.login_limiter is login_limiter
        assert Kwik(settings=settings, api_router=APIRouter()).app.state.login_limiter is None

    @pytest.mark.parametrize(
        ("login_limiter", "problem"),
        [
            (InMemoryLoginLimiter, "the class kwik.auth.limiter.InMemoryLoginLimiter itself"),
            (WithoutFailed(), f"{__name__}.WithoutFailed, which lacks the limiter methods failed"),
            (OnlyAProtocol(), f"{__name__}.OnlyAProtocol, which lacks the limiter methods admit, succeeded, failed"),
            (SyncLimiter(), f"{__name__}.SyncLimiter, whose methods admit are not coroutine functions"),
        ],
    )
    def test_what_is_no_limiter(self, settings: BaseKwikSettings, login_limiter: object, problem: str) -> None:
        """It is refused at once, and not at the first login."""
        message = f"login_limiter must be a limiter whose methods are coroutine functions (async def), not {problem}"
        with pytest.raises(TypeError, match=f"^{re.escape(message)}$"):
            Kwik(settings=settings, api_router=APIRouter(), login_limiter=login_limiter)  # type: ignore[arg-type]

    def test_the_required_methods_are_those_of_the_protocol(self) -> None:
        """A method that is added to one has to be added to the other."""
        assert {name for name in vars(LoginLimiter) if not name.startswith("_")} == set(_LIMITER_METHODS)
