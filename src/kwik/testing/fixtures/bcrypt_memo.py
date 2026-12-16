"""
Memoization of bcrypt for the test suite.

Cost-12 hashing takes about 240 ms and a suite hashes the same few passwords thousands of times.
:class:`BcryptMemo` makes ``bcrypt.gensalt`` hand out one salt per ``(rounds, prefix)``, so equal
passwords share a salt, and answers a repeated ``bcrypt.hashpw`` or ``bcrypt.checkpw`` from memory.
Every value is a real bcrypt result at the requested cost, so cost checks still pass.

A consequence: users created with the same password get equal hashes, and so equal ``pwd`` token
fingerprints. A test whose assertion needs two hashes to differ gives its users distinct passwords or
carries ``@pytest.mark.real_bcrypt``, which bypasses the memo.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import bcrypt
import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

_DEFAULT_ROUNDS = 12
_DEFAULT_PREFIX = b"2b"


class BcryptMemo:
    """Replace ``bcrypt.gensalt``, ``bcrypt.hashpw`` and ``bcrypt.checkpw`` with memoizing versions."""

    def __init__(self) -> None:
        """Create an uninstalled memo with empty caches; it starts active."""
        self.active = True
        self.salts: dict[tuple[int, bytes], bytes] = {}
        self.hashes: dict[tuple[bytes, bytes], bytes] = {}
        self.checks: dict[tuple[bytes, bytes], bool] = {}
        self._real_gensalt = bcrypt.gensalt
        self._real_hashpw = bcrypt.hashpw
        self._real_checkpw = bcrypt.checkpw

    def install(self) -> None:
        """Patch the three bcrypt functions with the memoizing versions."""
        real_gensalt, real_hashpw, real_checkpw = self._real_gensalt, self._real_hashpw, self._real_checkpw

        def gensalt(rounds: int = _DEFAULT_ROUNDS, prefix: bytes = _DEFAULT_PREFIX) -> bytes:
            if not self.active:
                return real_gensalt(rounds, prefix)
            key = (rounds, prefix)
            if key not in self.salts:
                self.salts[key] = real_gensalt(rounds, prefix)
            return self.salts[key]

        def hashpw(password: bytes, salt: bytes) -> bytes:
            if not self.active:
                return real_hashpw(password, salt)
            key = (password, salt)
            if key not in self.hashes:
                self.hashes[key] = real_hashpw(password, salt)
            return self.hashes[key]

        def checkpw(password: bytes, hashed_password: bytes) -> bool:
            if not self.active:
                return real_checkpw(password, hashed_password)
            key = (password, hashed_password)
            if key not in self.checks:
                self.checks[key] = real_checkpw(password, hashed_password)
            return self.checks[key]

        bcrypt.gensalt = gensalt
        bcrypt.hashpw = hashpw
        bcrypt.checkpw = checkpw

    def uninstall(self) -> None:
        """Restore the real bcrypt functions."""
        bcrypt.gensalt = self._real_gensalt
        bcrypt.hashpw = self._real_hashpw
        bcrypt.checkpw = self._real_checkpw


@pytest.fixture(scope="session", autouse=True)
def _kwik_bcrypt_memo() -> Generator[BcryptMemo, None, None]:
    """Memoize bcrypt for the whole session, at the production cost."""
    memo = BcryptMemo()
    memo.install()
    try:
        yield memo
    finally:
        memo.uninstall()


@pytest.fixture(autouse=True)
def _kwik_bcrypt_memo_scope(
    request: pytest.FixtureRequest,
    _kwik_bcrypt_memo: BcryptMemo,
) -> Generator[None, None, None]:
    """Switch the memo off for a test marked ``real_bcrypt``, and back on afterwards."""
    _kwik_bcrypt_memo.active = request.node.get_closest_marker("real_bcrypt") is None
    try:
        yield
    finally:
        _kwik_bcrypt_memo.active = True
