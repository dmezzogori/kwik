"""
Fixtures and helpers shared by the 1.x and the 2.0 test suites.

They have no 2.0 counterpart: the 1.x root conftest star-imports this module, and the 2.0 one activates it as a plugin.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Generator

    from loguru import Message

__all__ = ["loguru_messages", "production_env"]

MARKER_PREFIX = "kwik-test-commit:"


def marker_name() -> str:
    """Return a unique name for a row a test commits for real, so its clean-up deletes only that row."""
    return f"{MARKER_PREFIX}{uuid4()}"


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Production environment with no secret key configured."""
    monkeypatch.delenv("KWIK_SECRET_KEY", raising=False)
    monkeypatch.setenv("KWIK_APP_ENV", "production")
    return monkeypatch


@pytest.fixture
def loguru_messages() -> Generator[list[str], None, None]:
    """Collect every message logged through loguru during the test, formatted with its traceback."""
    messages: list[str] = []

    def sink(message: Message) -> None:
        messages.append(str(message))

    handler_id = logger.add(sink, level=0, colorize=False, backtrace=False, diagnose=False)
    try:
        yield messages
    finally:
        # A test that reconfigures logging has already removed every handler, this one included.
        with contextlib.suppress(ValueError):
            logger.remove(handler_id)
