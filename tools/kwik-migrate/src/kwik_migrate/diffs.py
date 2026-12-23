"""Unified diffs of the files that a command rewrites."""

from __future__ import annotations

import difflib
import io

ENCODING, ERRORS = "utf-8", "surrogateescape"


def unified_diff(before: bytes, after: bytes, name: str) -> str:
    """
    Return a unified diff of two versions of a file that ends with a newline, marking a last line without one.

    ``diff_bytes`` gives its bytes: the lines are those of the file, in the encoding of the file.
    """
    # ``str.splitlines`` also splits at form feeds and other characters that end no line for ``patch`` and ``git``.
    old, new = (io.StringIO(data.decode(ENCODING, ERRORS)).readlines() for data in (before, after))
    lines = difflib.unified_diff(old, new, fromfile=f"a/{name}", tofile=f"b/{name}")
    return "".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines)


def diff_bytes(diff: str) -> bytes:
    """Return a diff as it is written: what is no UTF-8 in a file is a surrogate in its diff, and a byte again here."""
    return diff.encode(ENCODING, ERRORS)
