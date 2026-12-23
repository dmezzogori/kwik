"""What Ctrl-C does to a command that works for a while and then writes many files."""

from __future__ import annotations

import signal
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


HELD = ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT")
"""Ctrl-C, ``kill``, a terminal that is closed, and Ctrl-\\; not every system has all of them."""


@contextmanager
def signals_held() -> Iterator[None]:
    """
    Let the signals that end a program wait, on systems that can: some of the files are worth nothing without the rest.

    One that came raises its ``KeyboardInterrupt``, or ends the program, when the outermost block is left.
    """
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    held = {getattr(signal, name) for name in HELD if hasattr(signal, name)}
    before = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def hides_interrupt(error: BaseException) -> bool:
    """
    Return whether Ctrl-C is behind an error.

    LibCST notes the position of each node when it is done with the node, also when a ``KeyboardInterrupt`` passes. The
    positions inside are missing then, and the ``KeyError`` about them takes the place of the interrupt.
    """
    found: BaseException | None = error
    while found is not None and not isinstance(found, KeyboardInterrupt):
        found = found.__context__
    return found is not None
