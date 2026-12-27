"""The limit on guessing passwords: what is counted, the protocol of a limiter, and one that counts in memory."""

from __future__ import annotations

import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import TYPE_CHECKING, Final, Protocol

from kwik.logging import logger

if TYPE_CHECKING:
    from fastapi.requests import HTTPConnection

__all__ = ["InMemoryLoginLimiter", "LoginAttempt", "LoginLimiter"]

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

# The purpose of a password, as against a code or a mail.
_LOGIN: Final = "login"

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
        """Log once that there are logins without an address, as behind a unix socket."""
        if self._has_missed_an_address or attempt.address is not None or attempt.purpose != _LOGIN:
            return
        self._has_missed_an_address = True
        logger.warning(
            "The login limit gets no address of the client, so it counts for the account alone, and anybody can make "
            "somebody else wait. See https://davide.mezzogori.com/kwik/authentication/#login-limit"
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

    __slots__ = ("blocked_until", "count", "updated_at")

    def __init__(self, count: int, updated_at: float, blocked_until: float) -> None:
        """Hold the failures in a row, the time of the last attempt, and the time when the wait ends."""
        self.count = count
        self.updated_at = updated_at
        self.blocked_until = blocked_until


class InMemoryLoginLimiter(_CountingLimiter):
    """
    A :class:`LoginLimiter` that counts in the memory of the worker.

    After five failures in a row for one account from one address, the next attempt has to wait 30 seconds, and each
    further failure doubles the wait, up to 15 minutes. During the wait no password is checked, not even the right one.
    A right one after it clears the count. A count that no attempt adds to is forgotten: after an hour below five
    failures, after a day from there on.

    Each worker counts for itself, and a restart clears the count. At most 50,000 entries are kept, and one that is in
    a wait goes last. ``SqlLoginLimiter`` counts in a table that all workers share.
    """

    def __init__(self, *, failures: int = 5, wait: float = 30, longest_wait: float = 900) -> None:
        """
        Set the rule: after `failures` failures in a row wait `wait` seconds, and twice as long after each further one.

        Raises:
            ValueError: If `failures` is below 1, `wait` is not above 0, or `longest_wait` is shorter than `wait`.

        """
        super().__init__(failures=failures, wait=wait, longest_wait=longest_wait)
        self._secret = secrets.token_bytes(32)
        # Those that may go on, and those that have had to wait. Both are in the order of the last attempt.
        self._few: dict[str, _Entry] = {}
        self._many: dict[str, _Entry] = {}

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """Count the attempt and return None, or return the seconds that are left of the wait."""
        self._note_missing_address(attempt)
        # Nothing is awaited from here on, so no other attempt comes in between.
        now = _now()
        key = _digest(self._secret, *attempt.counted)
        self._forget(now)
        entry = self._many.get(key)
        if entry is not None and entry.blocked_until > now:
            return entry.blocked_until - now

        entry = self._few.pop(key, None) or self._many.pop(key, None)
        count = 1 if entry is None else entry.count + 1
        if entry is None:
            self._make_room()
        wait = self._rule.wait_after(count)
        (self._many if wait else self._few)[key] = _Entry(count, updated_at=now, blocked_until=now + wait)
        if wait:
            self._note_wait(attempt, key, count)
        return None

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """Clear the count."""
        key = _digest(self._secret, *attempt.counted)
        self._few.pop(key, None)
        self._many.pop(key, None)

    def _forget(self, now: float) -> None:
        """Drop the entries without an attempt for so long that they count no more; the oldest are at the front."""
        for entries, lasts in ((self._few, _FORGET_FEW_AFTER), (self._many, _FORGET_MANY_AFTER)):
            while entries:
                key, oldest = next(iter(entries.items()))
                if max(oldest.updated_at + lasts, oldest.blocked_until) > now:
                    break
                del entries[key]

    def _make_room(self) -> None:
        """Drop an entry when there is no room for another: one that may go on, else the wait that ends first."""
        if len(self._few) + len(self._many) < _MAX_ENTRIES:
            return
        if self._few:
            del self._few[next(iter(self._few))]
        else:
            del self._many[min(self._many, key=lambda key: self._many[key].blocked_until)]
