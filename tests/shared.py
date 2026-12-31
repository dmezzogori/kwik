"""Fixtures and helpers for the whole test suite, a plugin that the root conftest activates."""

from contextlib import ExitStack
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from kwik.logging import logger
from kwik.testing import using

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from loguru import Message

    from kwik.crud import CRUDUsers

    type ReplaceCRUDUsers = Callable[[type[CRUDUsers]], None]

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
def replace_crud_users() -> Generator[ReplaceCRUDUsers]:
    """Return a function that lets `crud_users` hand on to an instance of a class until the end of the test."""
    with ExitStack() as blocks:

        def replace(cls: type[CRUDUsers]) -> None:
            blocks.enter_context(using(crud_users=cls()))

        yield replace


@pytest.fixture
def loguru_messages() -> Generator[list[str]]:
    """Collect every message logged through loguru during the test, formatted with its traceback."""
    messages: list[str] = []

    def sink(message: Message) -> None:
        messages.append(str(message))

    handler_id = logger.add(sink, level=0, colorize=False, backtrace=False, diagnose=False)
    try:
        yield messages
    finally:
        logger.remove(handler_id)
