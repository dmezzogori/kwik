"""Tests for the helpers that tell coroutine callables from sync ones and name a callable in a message."""

from __future__ import annotations

from functools import partial, wraps
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec

import pytest

from kwik._callables import (
    describe_callable,
    is_async_generator_callable,
    is_coroutine_callable,
    is_generator_callable,
    is_sync_function,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator


async def coroutine_function() -> None:
    """Do nothing."""


def plain_function() -> None:
    """Do nothing."""


def generator_function() -> Generator[None, None, None]:
    """Yield once."""
    yield


async def async_generator_function() -> AsyncGenerator[None, None]:
    """Yield once."""
    yield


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


class GeneratorCallable:
    """An object whose ``__call__`` is a generator function."""

    def __call__(self) -> Generator[None, None, None]:
        """Yield once."""
        yield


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
        (generator_function, False),
        (async_generator_function, False),
        (MagicMock(), False),
        (MagicMock(spec=plain_function), False),
        (Mock(spec=plain_function), False),
        (create_autospec(AsyncCallable, instance=True).plain_method, False),
        (MagicMock(spec=coroutine_function), True),
        (AsyncMock(spec=plain_function), True),
        (create_autospec(AsyncCallable, instance=True).coroutine_method, True),
    ],
)
def test_is_coroutine_callable(fn: Callable[..., Any], *, expected: bool) -> None:
    """A coroutine function and an object with an async ``__call__`` count, also in partials; nothing else does."""
    assert is_coroutine_callable(fn) is expected


@pytest.mark.parametrize(
    ("fn", "generator", "async_generator"),
    [
        (generator_function, True, False),
        (partial(generator_function), True, False),
        (GeneratorCallable(), True, False),
        (partial(GeneratorCallable()), True, False),
        (async_generator_function, False, True),
        (partial(async_generator_function), False, True),
        (plain_function, False, False),
        (coroutine_function, False, False),
        (MagicMock(), False, False),
        (MagicMock(spec=plain_function), False, False),
        (Mock(spec=plain_function), False, False),
    ],
)
def test_generator_callables(fn: Callable[..., Any], *, generator: bool, async_generator: bool) -> None:
    """Generator functions and async generator functions are told apart, also in partials and as a ``__call__``."""
    assert is_generator_callable(fn) is generator
    assert is_async_generator_callable(fn) is async_generator


@pytest.mark.parametrize(
    ("fn", "expected"),
    [
        (plain_function, True),
        (partial(plain_function), True),
        (generator_function, True),
        (PlainCallable(), True),
        (AsyncCallable().plain_method, True),
        (coroutine_function, False),
        (partial(coroutine_function), False),
        (async_generator_function, False),
        (AsyncCallable(), False),
        (logged(coroutine_function), False),
        (partial(logged(coroutine_function)), False),
        (PlainCallable, False),
        (partial(PlainCallable), False),
    ],
)
def test_is_sync_function(fn: Callable[..., Any], *, expected: bool) -> None:
    """What FastAPI runs in a thread counts, except a class; the wrapper of a coroutine function is awaited."""
    assert is_sync_function(fn) is expected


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


def test_describe_callable_without_a_module_name() -> None:
    """A wrapper made with `exec` in a namespace without ``__name__`` is named without a module."""
    namespace: dict[str, Any] = {}
    exec("def made(*args): ...", namespace)  # noqa: S102 - how older versions of `decorator` make their wrappers

    assert (
        describe_callable(wraps(plain_function)(namespace["made"])) == f"made (a wrapper of {__name__}.plain_function)"
    )
