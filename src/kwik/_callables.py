"""Helpers that tell what kind of function a callable is, and name a callable in a message."""

from __future__ import annotations

import inspect
from functools import partial
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable


def _unwrap_partial(fn: object) -> object:
    """Return what a ``functools.partial`` calls in the end, or `fn` itself when it is not one."""
    while isinstance(fn, partial):
        fn = fn.func
    return fn


def _target_or_call_matches(fn: object, predicate: Callable[[object], bool]) -> bool:
    """
    Return whether `predicate` holds for what `fn` calls in the end, or for the ``__call__`` of that object.

    A mock with the spec of a function may have a mock for its code, which `inspect` misreads: such code tells nothing.
    """
    target = _unwrap_partial(fn)
    flags = getattr(getattr(target, "__code__", None), "co_flags", 0)
    return (isinstance(flags, int) and predicate(target)) or predicate(type(target).__call__)


def is_coroutine_callable(fn: object) -> bool:
    """
    Return whether calling `fn` gives a coroutine, as far as can be told without calling it.

    True for a coroutine function and for an object whose ``__call__`` is one, also inside ``functools.partial``. A
    plain function that returns a coroutine cannot be recognised.
    """
    return _target_or_call_matches(fn, inspect.iscoroutinefunction)


def is_generator_callable(fn: object) -> bool:
    """Return whether `fn` is a generator function, or an object whose ``__call__`` is one, also in a partial."""
    return _target_or_call_matches(fn, inspect.isgeneratorfunction)


def is_async_generator_callable(fn: object) -> bool:
    """Return whether `fn` is an async generator function, or an object whose ``__call__`` is one, also in a partial."""
    return _target_or_call_matches(fn, inspect.isasyncgenfunction)


def is_sync_function(fn: object) -> bool:
    """
    Return whether FastAPI runs `fn` in a worker thread: a function, or an object, that is neither async nor a class.

    As FastAPI does, a wrapper made with ``functools.wraps`` counts as async when it or what it wraps is. A class does
    not count, since its constructor cannot be async.
    """
    target = inspect.unwrap(cast("Callable[..., object]", _unwrap_partial(fn)))
    is_async = any(is_coroutine_callable(each) or is_async_generator_callable(each) for each in (fn, target))
    return not is_async and not inspect.isclass(target)


def describe_callable(fn: object) -> str:
    """
    Return the module and qualified name of `fn`, for a message.

    A ``functools.partial`` is named by the function it calls, and a callable object by its class. A decorator's
    wrapper made with ``functools.wraps`` carries the name of what it wraps: it is named by its own code, followed by
    that name.
    """
    target = _unwrap_partial(fn)
    named = target if hasattr(target, "__qualname__") else type(target)
    name = ".".join(part for part in (named.__module__, named.__qualname__) if part)
    function = target.__func__ if inspect.ismethod(target) else target
    if not inspect.isfunction(function) or not hasattr(function, "__wrapped__"):
        return name
    # A function made with `exec`, as older versions of the `decorator` library make wrappers, may have no module name.
    own_module = function.__globals__.get("__name__")
    own_name = ".".join(part for part in (own_module, function.__code__.co_qualname) if part)
    return name if own_name == name else f"{own_name} (a wrapper of {name})"
