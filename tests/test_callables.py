"""Tests for the helpers that tell coroutine callables from sync ones and name a callable in a message."""

from __future__ import annotations

from functools import partial, wraps
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from kwik._callables import describe_callable, is_coroutine_callable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


async def coroutine_function() -> None:
    """Do nothing."""


def plain_function() -> None:
    """Do nothing."""


def logged(fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """Wrap `fn` in a sync function that returns what it returns, as many decorators do."""

    @wraps(fn)
    def wrapper() -> Awaitable[None]:
        return fn()

    return wrapper


class AsyncCallable:
    """An object with an async ``__call__``, and one method of each kind."""

    async def __call__(self) -> None:
        """Do nothing."""

    async def coroutine_method(self) -> None:
        """Do nothing."""

    def plain_method(self) -> None:
        """Do nothing."""


class PlainCallable:
    """An object with a sync ``__call__``."""

    def __call__(self) -> None:
        """Do nothing."""


@pytest.mark.parametrize(
    ("fn", "expected"),
    [
        (coroutine_function, True),
        (partial(coroutine_function), True),
        (AsyncCallable(), True),
        (partial(AsyncCallable()), True),
        (partial(partial(AsyncCallable())), True),
        (AsyncCallable().coroutine_method, True),
        (AsyncMock(), True),
        (plain_function, False),
        (partial(plain_function), False),
        (PlainCallable(), False),
        (partial(PlainCallable()), False),
        (AsyncCallable().plain_method, False),
        (AsyncCallable, False),
        (logged(coroutine_function), False),
        (MagicMock(), False),
    ],
)
def test_is_coroutine_callable(fn: Callable[..., Any], *, expected: bool) -> None:
    """A coroutine function and an object with an async ``__call__`` count, also in partials; nothing else does."""
    assert is_coroutine_callable(fn) is expected


@pytest.mark.parametrize(
    ("fn", "name"),
    [
        (plain_function, f"{__name__}.plain_function"),
        (partial(partial(plain_function)), f"{__name__}.plain_function"),
        (PlainCallable(), f"{__name__}.PlainCallable"),
        (partial(PlainCallable()), f"{__name__}.PlainCallable"),
        (PlainCallable, f"{__name__}.PlainCallable"),
        (AsyncCallable().plain_method, f"{__name__}.AsyncCallable.plain_method"),
        ([].append, "list.append"),
        (
            logged(coroutine_function),
            f"{__name__}.logged.<locals>.wrapper (a wrapper of {__name__}.coroutine_function)",
        ),
        (wraps(PlainCallable())(plain_function), f"{__name__}.plain_function"),
    ],
    ids=[
        "function",
        "partial",
        "object",
        "partial-object",
        "class",
        "method",
        "builtin",
        "wrapper",
        "wrapper-of-object",
    ],
)
def test_describe_callable(fn: Callable[..., Any], name: str) -> None:
    """The name is that of a partial's function, an object's class, and a decorator's wrapper with what it wraps."""
    assert describe_callable(fn) == name
