"""The limit on guessing passwords: what is counted, the protocol of a limiter, and one that counts in memory."""

from __future__ import annotations

import hmac
import json
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import TYPE_CHECKING, Final, Protocol

from kwik.auth.store import _protocol_problem, _refuse
from kwik.exceptions import AuthenticationFailedError, TooManyRequestsError
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi.requests import HTTPConnection

__all__ = ["InMemoryLoginLimiter", "LoginAttempt", "LoginLimiter", "limited_attempt"]

_SECONDS_PER_HOUR: Final = 3600

# How long a count lasts without an attempt: below the number of free failures, and from there on.
_FORGET_FEW_AFTER: Final = _SECONDS_PER_HOUR
_FORGET_MANY_AFTER: Final = 24 * _SECONDS_PER_HOUR

# An entry takes about 250 bytes, so a worker spends 13 MB at most.
_MAX_ENTRIES = 50_000

# An IPv6 client has a network of this size to itself, and can send from every address of it.
_IPV6_CLIENT_PREFIX: Final = 64

# Doubling this often makes 30 seconds longer than any wait, and does not overflow a float or a number of PostgreSQL.
_MAX_DOUBLINGS: Final = 30

# How much of a hash is in the log: enough to tell two accounts apart.
_LOGGED_CHARACTERS: Final = 8

# The purposes of kwik's own attempts: a password, a request for a link, and the mail with the link.
_LOGIN: Final = "login"
_RESET_REQUEST: Final = "password-reset"
_RESET_MAIL: Final = "password-reset-mail"

_now = time.monotonic


def _network_of(address: str | None) -> str:
    """
    Return the address that stands for all addresses of one client.

    That is the first one of the /64 network for IPv6. An IPv4 address that is written as IPv6 is the IPv4 address. No
    address gives an empty string, and what is none, as the name of a test client, stands for itself.
    """
    if address is None:
        return ""
    try:
        parsed = ip_address(address)
    except ValueError:
        return address
    if not isinstance(parsed, IPv6Address):
        return str(parsed)
    if parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    return str(IPv6Network((int(parsed), _IPV6_CLIENT_PREFIX), strict=False).network_address)


def _digest(secret: bytes, *parts: str) -> str:
    """Return a hash of `parts` that says nothing about them to somebody without the `secret`: 64 characters."""
    # JSON keeps the parts apart, whatever is in them, and can write a text that UTF-8 cannot.
    return hmac.new(secret, json.dumps(parts).encode(), "sha256").hexdigest()


@dataclass(frozen=True, kw_only=True)
class LoginAttempt:
    """
    One attempt that a limiter admits or not.

    ``username`` is what identifies the account, as the client has sent it, and ``address`` the address of the client,
    or None when the server knows none. The ``purpose`` keeps attempts of another kind apart, as those for a code from
    those for a password. ``request`` is the request of the attempt, if there is one. Who it was is not in the text of
    the object, so it does not get into a log by accident.
    """

    username: str = field(repr=False)
    address: str | None = field(repr=False)
    request: HTTPConnection | None = field(default=None, repr=False)
    purpose: str = _LOGIN

    @property
    def counted(self) -> tuple[str, str, str]:
        """
        The purpose, the network of the client and the account, as kwik counts them.

        The account is in lower case and without spaces around it. An IPv6 client is counted by its /64 network, since
        it has all addresses of it.
        """
        return self.purpose, _network_of(self.address), self.username.strip().lower()


class LoginLimiter(Protocol):
    """
    What decides whether somebody may try a password now.

    An application can write its own. Every method is a coroutine. Kwik calls ``admit`` before it checks a password, and
    ``succeeded`` or ``failed`` after it. It calls neither when the check has ended with another error, as one of the
    database, so an attempt has to be counted by ``admit``: that also keeps many attempts at the same moment from all
    being admitted.
    """

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """Count the attempt and return None, or return the seconds to wait before the next one."""

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Learn that the password was right."""

    async def failed(self, attempt: LoginAttempt) -> None:
        """Learn that the password was wrong."""


# The methods a limiter must have: those the protocol declares.
_LIMITER_METHODS = ("admit", "succeeded", "failed")


def _check_limiter(limiter: object, argument: str) -> None:
    """
    Refuse an object that cannot serve as a limiter, naming the `argument` that got it.

    Raises:
        TypeError: If it is a class, lacks a method of ``LoginLimiter``, or has one that is no coroutine function.

    """
    problem = _protocol_problem(limiter, protocol=LoginLimiter, methods=_LIMITER_METHODS, kind="limiter")
    _refuse(argument, kind="limiter", problem=problem)


def _limiter_of(request: HTTPConnection | None) -> LoginLimiter | None:
    """Return the login limiter of the application that serves `request`, or None when there is none."""
    return None if request is None else getattr(request.app.state, "login_limiter", None)


def _address_of(request: HTTPConnection) -> str | None:
    """Return the address of the client, as the server and the middlewares for proxies have it."""
    return None if request.client is None else request.client.host


@asynccontextmanager
async def _limited(
    request: HTTPConnection | None, *, username: str, purpose: str = _LOGIN, wrong: tuple[type[Exception], ...]
) -> AsyncGenerator[None, None]:
    """Do what `limited_attempt` does, where the errors `wrong` are those of a wrong password."""
    limiter = _limiter_of(request)
    if request is None or limiter is None:
        yield
        return
    attempt = LoginAttempt(username=username, address=_address_of(request), request=request, purpose=purpose)
    seconds = await limiter.admit(attempt)
    if seconds is not None:
        raise TooManyRequestsError(seconds, "Too many attempts")
    try:
        yield
    except wrong:
        await limiter.failed(attempt)
        raise
    await limiter.succeeded(attempt)


@asynccontextmanager
async def limited_attempt(
    request: HTTPConnection | None, *, username: str, purpose: str = _LOGIN
) -> AsyncGenerator[None, None]:
    """
    Put the login limiter of the application around the check of a password, in a login of your own.

    ``async with limited_attempt(request, username=...):`` runs its block only when the limiter admits the attempt. An
    ``AuthenticationFailedError`` in it counts as a failure, and an end without an error as a success. After any other
    error the limiter learns neither: kwik's own have counted the attempt all the same.

    ``username`` is what identifies the account, and the address is that of the client of the request. Attempts with
    another ``purpose`` are counted apart, as those for the code of a second factor. Without a limiter, or without a
    request, the block just runs. The limiter is that of the application of the request, so an application that is
    mounted inside another one has its own.

    Raises:
        TooManyRequestsError: If the limiter says to wait: 429, with the seconds in ``Retry-After``.

    """
    async with _limited(request, username=username, purpose=purpose, wrong=(AuthenticationFailedError,)):
        yield


@dataclass(frozen=True)
class _Rule:
    """How long to wait after a number of failures in a row: a wait that doubles with each, up to a longest one."""

    failures: int
    wait: float
    longest_wait: float

    def __post_init__(self) -> None:
        """
        Refuse numbers that make no rule.

        Raises:
            ValueError: If no failure is free, there is no wait, or the longest one is shorter than the first.

        """
        # Written so that a NaN is refused too.
        if not self.failures >= 1:
            msg = f"failures must be at least 1, and is {self.failures}"
            raise ValueError(msg)
        if not self.wait > 0:
            msg = f"wait must be more than 0 seconds, and is {self.wait}"
            raise ValueError(msg)
        if not self.longest_wait >= self.wait:
            msg = f"longest_wait must be at least the first wait of {self.wait} seconds, and is {self.longest_wait}"
            raise ValueError(msg)

    def wait_after(self, count: int) -> float:
        """Return the seconds to wait after `count` failures."""
        if count < self.failures:
            return 0
        return min(self.longest_wait, self.wait * 2 ** min(count - self.failures, _MAX_DOUBLINGS))


class _CountingLimiter:
    """What the limiters of kwik share: their rule, and what they write into the log."""

    def __init__(self, *, failures: int = 5, wait: float = 30, longest_wait: float = 900) -> None:
        """
        Set the rule: after `failures` failures in a row wait `wait` seconds, and twice as long after each further one.

        Raises:
            ValueError: If `failures` is below 1, `wait` is not above 0, or `longest_wait` is shorter than `wait`.

        """
        self._rule = _Rule(failures, wait, longest_wait)
        self._has_missed_an_address = False

    async def failed(self, attempt: LoginAttempt) -> None:
        """Do nothing: the attempt was counted when it was admitted."""

    def _note_missing_address(self, attempt: LoginAttempt) -> None:
        """Log once that clients have no address, as behind a unix socket, where kwik counts by the address."""
        counts_by_address = attempt.purpose in {_LOGIN, _RESET_REQUEST}
        if self._has_missed_an_address or attempt.address is not None or not counts_by_address:
            return
        self._has_missed_an_address = True
        logger.warning(
            "A limiter gets no address of the client for the purpose {}, so it counts all clients as one, and anybody "
            "can make somebody else wait. See https://davide.mezzogori.com/kwik/authentication/#login-limit",
            attempt.purpose,
        )

    def _note_wait(self, attempt: LoginAttempt, key: str, count: int) -> None:
        """Log that attempt number `count` starts a wait, with the first characters of `key` in place of a name."""
        logger.warning(
            "Attempt {} in a row of {} ({}): unless it succeeds, the next one has to wait {:g} seconds.",
            count,
            key[:_LOGGED_CHARACTERS],
            attempt.purpose,
            self._rule.wait_after(count),
        )


class _Entry:
    """What is known of one account at one address."""

    __slots__ = ("blocked_until", "count", "has_waited", "updated_at")

    def __init__(self) -> None:
        """Begin with an account of which nothing is known."""
        self.count = 0
        self.has_waited = False
        self.updated_at = 0.0
        self.blocked_until = 0.0

    def is_forgotten(self, now: float) -> bool:
        """Return whether there was no attempt for so long that the count begins again."""
        lasts = _FORGET_MANY_AFTER if self.has_waited else _FORGET_FEW_AFTER
        return max(self.updated_at + lasts, self.blocked_until) <= now


class InMemoryLoginLimiter(_CountingLimiter):
    """
    A :class:`LoginLimiter` that counts in the memory of the worker.

    After five failures in a row for one account from one address, the next attempt has to wait 30 seconds, and each
    further failure doubles the wait, up to 15 minutes. During the wait no password is checked, not even the right one.
    A right one after it clears the count. A count that no attempt adds to is forgotten: after an hour below five
    failures, after a day from there on.

    Each worker counts for itself, and a restart clears the count. At most 50,000 entries are kept. When there are more,
    those go first of which no password was checked, since they cost nothing to make, and those in a wait go last.
    ``SqlLoginLimiter`` counts in a table that all workers share.
    """

    def __init__(self, *, failures: int = 5, wait: float = 30, longest_wait: float = 900) -> None:
        """
        Set the rule: after `failures` failures in a row wait `wait` seconds, and twice as long after each further one.

        Raises:
            ValueError: If `failures` is below 1, `wait` is not above 0, or `longest_wait` is shorter than `wait`.

        """
        super().__init__(failures=failures, wait=wait, longest_wait=longest_wait)
        self._secret = secrets.token_bytes(32)
        # Those of which no password was checked, then those that may go on, and those that have had to wait. Each is in
        # the order of the last attempt.
        self._unchecked: dict[str, _Entry] = {}
        self._few: dict[str, _Entry] = {}
        self._many: dict[str, _Entry] = {}

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """Count the attempt and return None, or return the seconds that are left of the wait."""
        self._note_missing_address(attempt)
        # Nothing is awaited from here on, so no other attempt comes in between.
        now = _now()
        key = _digest(self._secret, *attempt.counted)
        self._forget(now)
        was_checked = key not in self._unchecked
        entry = self._find(key)
        if entry is not None and entry.blocked_until > now:
            return entry.blocked_until - now

        self._drop(key)
        if entry is None or entry.is_forgotten(now):
            entry, was_checked = _Entry(), False
            self._make_room()
        entry.count += 1
        entry.updated_at = now
        wait = self._rule.wait_after(entry.count)
        entry.has_waited = wait > 0
        entry.blocked_until = now + wait
        self._keep(key, entry, was_checked=was_checked)
        if wait:
            self._note_wait(attempt, key, entry.count)
        return None

    async def failed(self, attempt: LoginAttempt) -> None:
        """Learn that a password was checked: the attempt was counted already, but now the count is worth more."""
        key = _digest(self._secret, *attempt.counted)
        entry = self._unchecked.pop(key, None)
        if entry is not None:
            self._keep(key, entry, was_checked=True)

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Clear the count."""
        self._drop(_digest(self._secret, *attempt.counted))

    def _clear(self) -> None:
        """Forget everybody, as the testing plugin does before each test."""
        for entries in (self._unchecked, self._few, self._many):
            entries.clear()

    def _find(self, key: str) -> _Entry | None:
        """Return the entry of `key`, if there is one."""
        return self._unchecked.get(key) or self._few.get(key) or self._many.get(key)

    def _drop(self, key: str) -> None:
        """Take the entry of `key` out, if there is one."""
        for entries in (self._unchecked, self._few, self._many):
            entries.pop(key, None)

    def _keep(self, key: str, entry: _Entry, *, was_checked: bool) -> None:
        """Put an entry at the end of those of its kind."""
        checked = self._many if entry.has_waited else self._few
        (checked if was_checked else self._unchecked)[key] = entry

    def _forget(self, now: float) -> None:
        """Drop the entries that count no more, as far as they are the oldest of their kind."""
        for entries in (self._unchecked, self._few, self._many):
            while entries:
                key, oldest = next(iter(entries.items()))
                if not oldest.is_forgotten(now):
                    break
                del entries[key]

    def _make_room(self) -> None:
        """Drop an entry when there is no room for another one."""
        if len(self._unchecked) + len(self._few) + len(self._many) < _MAX_ENTRIES:
            return
        if entries := self._unchecked or self._few:
            del entries[next(iter(entries))]
        else:
            # The wait that ends first. To look at all takes 4 ms, and to fill this took 250,000 checks of a password.
            del self._many[min(self._many, key=lambda key: self._many[key].blocked_until)]
