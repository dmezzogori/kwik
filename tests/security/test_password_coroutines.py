"""The password coroutines hash and check without blocking the event loop."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import patch

import anyio
import anyio.to_thread
import pytest

import kwik._security_core as security_core
from kwik import security
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES
from kwik.exceptions.users import PasswordTooLongError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

PASSWORD = "correct horse battery staple"
OTHER_PASSWORD = "another passphrase entirely"
MALFORMED_HASH = "not a bcrypt hash"
BLOCK_SECONDS = 0.3
TICK_SECONDS = 0.01
MIN_TICKS_WHILE_HASHING = 5
SLOW_HASH = "slow hash"
LOOPS = 4


async def test_round_trip() -> None:
    """A hash made by ``hash_password`` verifies for the same password only."""
    hashed = await security.hash_password(PASSWORD)
    assert hashed != PASSWORD
    assert await security.check_password(PASSWORD, hashed) is True
    assert await security.check_password(OTHER_PASSWORD, hashed) is False


async def test_hash_is_compatible_with_the_sync_helpers() -> None:
    """The coroutines and the sync helpers read each other's hashes."""
    assert security.verify_password(PASSWORD, await security.hash_password(PASSWORD)) is True
    assert await security.check_password(PASSWORD, security.get_password_hash(PASSWORD)) is True


async def test_check_password_rejects_a_malformed_hash() -> None:
    """A malformed hash is a mismatch, not an error."""
    assert await security.check_password(PASSWORD, MALFORMED_HASH) is False


async def test_hash_password_rejects_over_long_passwords() -> None:
    """The typed error of the sync helper reaches the awaiting caller."""
    with pytest.raises(PasswordTooLongError):
        await security.hash_password("a" * (BCRYPT_MAX_PASSWORD_BYTES + 1))


async def test_burn_password_check_async_returns_nothing() -> None:
    """The burn coroutine spends the time of a check and returns ``None``."""
    assert await security.burn_password_check_async(PASSWORD) is None


def test_an_unknown_address_costs_what_a_check_costs() -> None:
    """The hash that stands for the missing one has the cost of new passwords, and is there at the first use."""
    new_hash = security.get_password_hash(PASSWORD)

    assert security_core._HASH_OF_NO_ACCOUNT.split("$")[:3] == new_hash.split("$")[:3]
    with patch.object(security_core.bcrypt, "checkpw", return_value=False) as check:
        with patch.object(security_core.bcrypt, "hashpw") as make_hash:
            security.burn_password_check(PASSWORD)
        check.assert_called_once_with(PASSWORD.encode(), security_core._HASH_OF_NO_ACCOUNT.encode())
        make_hash.assert_not_called()


SLOW_CHECK_RESULT = True


@pytest.mark.parametrize(
    ("sync_name", "call", "expected"),
    [
        ("get_password_hash", lambda: security.hash_password(PASSWORD), SLOW_HASH),
        ("verify_password", lambda: security.check_password(PASSWORD, MALFORMED_HASH), SLOW_CHECK_RESULT),
        ("burn_password_check", lambda: security.burn_password_check_async(PASSWORD), None),
    ],
)
async def test_the_loop_keeps_ticking_while_a_coroutine_blocks(
    monkeypatch: pytest.MonkeyPatch, sync_name: str, call: Callable[[], Awaitable[object]], expected: object
) -> None:
    """Each coroutine runs its sync helper in a worker thread, so a ticker on the loop keeps ticking."""
    ticks = 0
    helper_threads: list[int] = []

    def slow(*_args: object) -> object:
        helper_threads.append(threading.get_ident())
        time.sleep(BLOCK_SECONDS)
        return expected

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(TICK_SECONDS)
            ticks += 1

    monkeypatch.setattr(security_core, sync_name, slow)
    async with anyio.create_task_group() as group:
        group.start_soon(ticker)
        await anyio.sleep(TICK_SECONDS)
        ticks_before = ticks
        assert await call() == expected
        ticks_during = ticks - ticks_before
        group.cancel_scope.cancel()
    assert helper_threads
    assert helper_threads != [threading.get_ident()]
    assert ticks_during >= MIN_TICKS_WHILE_HASHING


async def test_passwords_have_threads_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """At most one for each processor at once, and none of those that other blocking calls wait for."""
    lock = threading.Lock()
    running = 0
    most = 0

    def slow(*_args: object) -> bool:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(TICK_SECONDS)
        with lock:
            running -= 1
        return True

    processors = os.cpu_count()
    monkeypatch.setattr(security_core, "verify_password", slow)
    shared = anyio.to_thread.current_default_thread_limiter()
    borrowed = shared.borrowed_tokens
    async with anyio.create_task_group() as group:
        for _ in range(processors * 2):
            group.start_soon(security.check_password, PASSWORD, MALFORMED_HASH)
        await anyio.sleep(TICK_SECONDS / 2)
        assert shared.borrowed_tokens == borrowed

    assert 1 <= most <= processors


def test_each_event_loop_has_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task of a task queue runs on a loop of its own, also at the same time as others."""
    monkeypatch.setattr(security_core, "verify_password", lambda *_args: True)

    async def check() -> bool:
        return await security.check_password(PASSWORD, MALFORMED_HASH)

    with ThreadPoolExecutor() as threads:
        assert list(threads.map(lambda _: asyncio.run(check()), range(LOOPS))) == [True] * LOOPS


async def test_check_password_returns_false_for_an_over_long_password() -> None:
    """An over-long password is a mismatch for ``check_password``, not an error."""
    hashed = await security.hash_password(PASSWORD)
    assert await security.check_password("a" * (BCRYPT_MAX_PASSWORD_BYTES + 1), hashed) is False


def test_security_reexports_the_coroutines() -> None:
    """``kwik.security`` exposes the very functions defined in ``_security_core``."""
    assert security.hash_password is security_core.hash_password
    assert security.check_password is security_core.check_password
    assert security.burn_password_check_async is security_core.burn_password_check_async


@pytest.mark.parametrize("stored", [MALFORMED_HASH, "", "$2b$12$short"])
def test_a_hash_that_cannot_match_costs_a_check(stored: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An account with such a hash answers no faster than an unknown one, so its time does not tell it apart."""
    spent: list[str] = []
    check = security_core.bcrypt.checkpw

    def spy(password: bytes, hashed: bytes) -> bool:
        matches = check(password, hashed)
        spent.append(hashed.decode())
        return matches

    monkeypatch.setattr(security_core.bcrypt, "checkpw", spy)
    security.burn_password_check(PASSWORD)

    assert security.verify_password(PASSWORD, stored) is False

    assert spent == [spent[0]] * 2


@pytest.mark.parametrize("password", ["with a \x00 in it", "\ud800", "x" * (BCRYPT_MAX_PASSWORD_BYTES + 1)])
def test_a_password_that_bcrypt_refuses_matches_no_hash(password: str) -> None:
    """Whatever the stored hash is, the answer is no and not an error."""
    assert security.verify_password(password, MALFORMED_HASH) is False
    security.burn_password_check(password)
