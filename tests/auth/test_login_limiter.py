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
from tests.limiter_rules import ADDRESS, DAY, EMAIL, FAILURES, WAIT, LimiterRules, admitted, fail

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

LONGEST_WAIT = 900


def attempt(username: str = EMAIL, address: str | None = ADDRESS, purpose: str = "login") -> LoginAttempt:
    """Return an attempt of somebody at one address."""
    return LoginAttempt(username=username, address=address, purpose=purpose)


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


class MemoryBench:
    """A limiter in memory, with a clock that stands still until the test moves it."""

    def __init__(self) -> None:
        """Start at some time, with a limiter that has counted nothing."""
        self.now = 1000.0
        self.login_limiter = InMemoryLoginLimiter()

    def use(self, **numbers: float) -> None:
        """Take a limiter with other numbers."""
        self.login_limiter = InMemoryLoginLimiter(**numbers)  # type: ignore[arg-type]

    def attempt(self, **of: str | None) -> LoginAttempt:
        """Return an attempt."""
        return attempt(**of)  # type: ignore[arg-type]

    async def pass_by(self, seconds: float) -> None:
        """Move the clock."""
        self.now += seconds


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> MemoryBench:
    """Return a limiter that has counted nothing."""
    bench = MemoryBench()
    monkeypatch.setattr(limiter, "_now", lambda: bench.now)
    return bench


class TestInMemoryLoginLimiter(LimiterRules):
    """The count in the memory of a worker."""


class TestBound:
    """The memory that the count may take."""

    @pytest.fixture(autouse=True)
    def _room_for_three(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Leave room for no more."""
        monkeypatch.setattr(limiter, "_MAX_ENTRIES", 3)

    async def test_a_flood_does_not_end_a_wait(self, bench: MemoryBench) -> None:
        """Attempts for any number of other names leave it alone."""
        await fail(bench)
        for number in range(100):
            await fail(bench, 1, username=f"{number}@example.com")
        assert await admitted(bench) == [WAIT]

    async def test_a_flood_that_checks_no_password_ends_no_count(self, bench: MemoryBench) -> None:
        """Such attempts cost next to nothing, so whatever they fill goes before a password that was wrong."""
        await fail(bench, FAILURES - 1)
        for number in range(100):
            await admitted(bench, FAILURES, username=f"{number}@example.com")
        assert await admitted(bench, 2) == [None, WAIT]

    async def test_a_count_goes_on_where_nothing_was_checked(self, bench: MemoryBench) -> None:
        """An attempt counts, however it has ended."""
        await admitted(bench, 2)
        await fail(bench, FAILURES - 2)
        assert await admitted(bench) == [WAIT]

    async def test_the_oldest_goes_first(self, bench: MemoryBench) -> None:
        """The one that has not been used for the longest time, not the one that came first."""
        for name in "abc":
            await fail(bench, FAILURES - 2, username=name)
        await fail(bench, 1, username="a")
        await fail(bench, 1, username="d")
        assert await admitted(bench, 2, username="a") == [None, WAIT]
        assert await admitted(bench, 5, username="b") == [None] * FAILURES

    async def test_when_all_have_failed_the_wait_that_ended_first_goes(self, bench: MemoryBench) -> None:
        """A long wait stays, although it began before the short ones."""
        await fail(bench, username="long")
        await bench.pass_by(WAIT)
        await fail(bench, 1, username="long")
        await fail(bench, username="short")
        await fail(bench, username="shorter")
        await fail(bench, 1, username="new")
        assert await admitted(bench, username="long") == [2 * WAIT]
        assert await admitted(bench, username="shorter") == [WAIT]
        assert await admitted(bench, username="short") == [None]

    async def test_what_is_forgotten_makes_room(self, bench: MemoryBench) -> None:
        """Waits of last week do not push out the count of today."""
        for name in "abc":
            await fail(bench, username=name)
        await bench.pass_by(DAY + 1)
        await fail(bench, FAILURES - 1)
        await fail(bench, 1, username="other")
        assert await admitted(bench, 2) == [None, WAIT]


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
