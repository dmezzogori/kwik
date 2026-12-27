"""What every login limiter of kwik does, wherever it keeps the count: the tests that run for each of them."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import pytest

if TYPE_CHECKING:
    from kwik.auth import LoginAttempt, LoginLimiter

EMAIL = "ada@example.com"
OTHER_EMAIL = "grace@example.com"
ADDRESS = "192.0.2.1"
OTHER_ADDRESS = "192.0.2.2"

FAILURES = 5
WAIT = 30
HOUR = 3600
DAY = 24 * HOUR
# The clock of a database goes on while a test runs. This is longer, and shorter than any difference that counts.
SLACK = 5


class Bench(Protocol):
    """A limiter on which a test tries the rule, with its clock."""

    login_limiter: LoginLimiter

    def use(self, **numbers: float) -> None:
        """Take a limiter with other numbers."""

    def attempt(self, **of: str | None) -> LoginAttempt:
        """Return an attempt, by default of ada at one address with a password."""

    async def pass_by(self, seconds: float) -> None:
        """Let time pass."""


async def admitted(bench: Bench, times: int = 1, **of: str | None) -> list[float | None]:
    """Try several times in a row, and return what the limiter answers."""
    return [await bench.login_limiter.admit(bench.attempt(**of)) for _ in range(times)]


async def fail(bench: Bench, times: int = FAILURES, **of: str | None) -> None:
    """Fail several times in a row, with attempts that are all admitted."""
    for _ in range(times):
        attempt = bench.attempt(**of)
        assert await bench.login_limiter.admit(attempt) is None
        await bench.login_limiter.failed(attempt)


def about(seconds: float) -> object:
    """Return what equals a wait of that many seconds, of which a few may have passed."""
    return pytest.approx(seconds, abs=SLACK)


class LimiterRules:
    """The rule. The module that takes these tests over has a fixture `bench`."""

    async def test_the_fifth_failure_starts_a_wait(self, bench: Bench) -> None:
        """Five attempts are free, and the next has to wait half a minute."""
        assert await admitted(bench, 6) == [None] * FAILURES + [about(WAIT)]

    async def test_attempts_during_the_wait_do_not_lengthen_it(self, bench: Bench) -> None:
        """The wait ends when it was to end, however often somebody tries."""
        await fail(bench)
        await bench.pass_by(10)
        assert await admitted(bench, 20) == [about(WAIT - 10)] * 20
        await bench.pass_by(WAIT - 10)
        assert await admitted(bench) == [None]

    async def test_after_the_wait_one_more_is_admitted(self, bench: Bench) -> None:
        """Each one after it waits twice as long."""
        await fail(bench)
        for wait in (2 * WAIT, 4 * WAIT, 8 * WAIT, 16 * WAIT, 30 * WAIT, 30 * WAIT):
            await bench.pass_by(30 * WAIT)
            assert await admitted(bench, 2) == [None, about(wait)]

    async def test_a_right_password_clears_the_count(self, bench: Bench) -> None:
        """The next failure is the first one again, before the wait and after it."""
        await fail(bench, FAILURES - 1)
        await bench.login_limiter.succeeded(bench.attempt())
        await fail(bench)
        await bench.pass_by(WAIT)
        assert await admitted(bench) == [None]
        await bench.login_limiter.succeeded(bench.attempt())
        await fail(bench)
        assert await admitted(bench) == [about(WAIT)]

    async def test_a_right_password_clears_nobody_else(self, bench: Bench) -> None:
        """Not another account of the same address, nor the same account at another one."""
        others = [{"username": OTHER_EMAIL}, {"address": OTHER_ADDRESS}, {"purpose": "second-factor"}]
        for other in others:
            await fail(bench, **other)
        await bench.login_limiter.succeeded(bench.attempt())
        assert [await admitted(bench, **other) for other in others] == [[about(WAIT)]] * 3

    async def test_an_attempt_counts_before_it_has_failed(self, bench: Bench) -> None:
        """Saying that it failed adds nothing."""
        await admitted(bench, FAILURES - 1)
        await bench.login_limiter.failed(bench.attempt())
        assert await admitted(bench, 2) == [None, about(WAIT)]

    @pytest.mark.parametrize(
        "other",
        [{"username": OTHER_EMAIL}, {"address": OTHER_ADDRESS}, {"address": None}, {"purpose": "second-factor"}],
    )
    async def test_nobody_else_waits(self, bench: Bench, other: dict[str, str | None]) -> None:
        """Another account, address or purpose has a count of its own."""
        await fail(bench)
        assert await admitted(bench, **other) == [None]

    async def test_a_few_failures_are_forgotten_after_an_hour(self, bench: Bench) -> None:
        """The hour begins with the last attempt."""
        await fail(bench, 1)
        await bench.pass_by(HOUR - 60)
        await fail(bench, FAILURES - 2)
        await bench.pass_by(HOUR + 60)
        await fail(bench)
        assert await admitted(bench) == [about(WAIT)]

    async def test_a_few_failures_last_for_an_hour(self, bench: Bench) -> None:
        """Until then the count goes on."""
        await fail(bench, FAILURES - 1)
        await bench.pass_by(HOUR - 60)
        assert await admitted(bench, 2) == [None, about(WAIT)]

    async def test_a_wait_is_forgotten_after_a_day(self, bench: Bench) -> None:
        """Until then the next failure doubles the wait."""
        await fail(bench)
        await bench.pass_by(DAY - 60)
        assert await admitted(bench, 2) == [None, about(2 * WAIT)]
        await bench.pass_by(DAY + 60)
        await fail(bench)
        assert await admitted(bench) == [about(WAIT)]

    async def test_a_wait_of_more_than_a_day_lasts(self, bench: Bench) -> None:
        """Nothing is forgotten before its wait has ended."""
        bench.use(failures=1, wait=2 * DAY, longest_wait=2 * DAY)
        await fail(bench, 1)
        await bench.pass_by(DAY + 60)
        await fail(bench, 1, username=OTHER_EMAIL)
        assert await admitted(bench) == [about(DAY - 60)]

    async def test_the_start_of_a_wait_is_logged(self, bench: Bench, loguru_messages: list[str]) -> None:
        """One line with the count and a mark of the account, without the email and the address."""
        await fail(bench)
        await admitted(bench, 3)
        await bench.pass_by(WAIT)
        await fail(bench, 1)
        first, second = (message for message in loguru_messages if "Attempt" in message)
        assert "Attempt 5 " in first
        assert "30 seconds" in first
        assert "Attempt 6 " in second
        assert EMAIL not in first
        assert ADDRESS not in first

    async def test_a_login_without_an_address_is_logged_once(self, bench: Bench, loguru_messages: list[str]) -> None:
        """Then the limit counts for the account alone, and anybody can block it."""
        await admitted(bench, address=None, purpose="mail")
        assert [message for message in loguru_messages if "no address" in message] == []
        await admitted(bench, 3, address=None)
        assert len([message for message in loguru_messages if "no address" in message]) == 1
