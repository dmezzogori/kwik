"""Helpers that tell a coroutine callable from a sync one, and name a callable in a message."""

from __future__ import annotations

import inspect
from functools import partial


def _unwrap_partial(fn: object) -> object:
    """Return what a ``functools.partial`` calls in the end, or `fn` itself when it is not one."""
    while isinstance(fn, partial):
        fn = fn.func
    return fn


def is_coroutine_callable(fn: object) -> bool:
    """
    Return whether calling `fn` gives a coroutine, as far as can be told without calling it.

    True for a coroutine function and for an object whose ``__call__`` is one, also inside ``functools.partial``. A
    plain function that returns a coroutine cannot be recognised.
    """
    target = _unwrap_partial(fn)
    return inspect.iscoroutinefunction(target) or inspect.iscoroutinefunction(type(target).__call__)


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
    own_name = f"{function.__globals__['__name__']}.{function.__code__.co_qualname}"
    return name if own_name == name else f"{own_name} (a wrapper of {name})"
