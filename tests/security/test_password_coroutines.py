"""The password coroutines hash and check without blocking the event loop."""

from __future__ import annotations

import threading
import time

import anyio
import pytest

import kwik._security_core as security_core
from kwik import security
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES
from kwik.exceptions.users import PasswordTooLongError

PASSWORD = "correct horse battery staple"
OTHER_PASSWORD = "another passphrase entirely"
MALFORMED_HASH = "not a bcrypt hash"
BLOCK_SECONDS = 0.3
TICK_SECONDS = 0.01
MIN_TICKS_WHILE_HASHING = 5
SLOW_HASH = "slow hash"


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


async def test_the_loop_keeps_ticking_while_a_password_is_hashed() -> None:
    """The hash runs in a worker thread, so a ticker on the loop keeps ticking while it blocks."""
    ticks = 0
    hashing_threads: list[int] = []

    def slow_hash(_password: str) -> str:
        hashing_threads.append(threading.get_ident())
        time.sleep(BLOCK_SECONDS)
        return SLOW_HASH

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(TICK_SECONDS)
            ticks += 1

    monkey = pytest.MonkeyPatch()
    monkey.setattr(security_core, "get_password_hash", slow_hash)
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(ticker)
            await anyio.sleep(TICK_SECONDS)
            ticks_before = ticks
            assert await security.hash_password(PASSWORD) == SLOW_HASH
            ticks_during = ticks - ticks_before
            group.cancel_scope.cancel()
    finally:
        monkey.undo()
    assert hashing_threads
    assert hashing_threads != [threading.get_ident()]
    assert ticks_during >= MIN_TICKS_WHILE_HASHING


def test_security_reexports_the_coroutines() -> None:
    """``kwik.security`` exposes the very functions defined in ``_security_core``."""
    assert security.hash_password is security_core.hash_password
    assert security.check_password is security_core.check_password
    assert security.burn_password_check_async is security_core.burn_password_check_async
