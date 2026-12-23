"""Findings reported by the analysis commands."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from functools import total_ordering
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable

Severity = Literal["edit", "review", "info"]


def display_path(path: Path, root: Path | None) -> str:
    """Return ``path`` posix-style, relative to ``root`` when it lies under it; other absolute paths stay absolute."""
    if root is not None and path.is_absolute():
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()


@total_ordering
@dataclass(frozen=True)
class Entry:
    """One finding: a code at a location, with an optional suggested fix."""

    code: str
    path: Path
    line: int
    message: str
    fix: str | None = None
    severity: Severity = "review"
    family: str | None = None

    def _key(self) -> tuple[str, int, str, str, str, str, str]:
        return (str(self.path), self.line, self.code, self.message, self.severity, self.fix or "", self.family or "")

    def __lt__(self, other: object) -> bool:
        """Order by ``(path, line, code, message, severity, fix, family)``."""
        if not isinstance(other, Entry):
            return NotImplemented
        return self._key() < other._key()

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable mapping."""
        return {
            "code": self.code,
            "path": str(self.path),
            "line": self.line,
            "message": self.message,
            "fix": self.fix,
            "severity": self.severity,
            "family": self.family,
        }


class Report:
    """A collection of entries with text and JSON renderings; paths are rendered relative to ``root``."""

    def __init__(self, root: Path | None = None) -> None:
        """Create an empty report."""
        self.root = root.resolve() if root is not None else None
        self._entries: list[Entry] = []

    def add(self, entry: Entry) -> None:
        """Add one entry."""
        self._entries.append(entry)

    def extend(self, entries: Iterable[Entry]) -> None:
        """Add several entries."""
        self._entries.extend(entries)

    @property
    def entries(self) -> list[Entry]:
        """Return the entries ordered by path, line and code."""
        return sorted(self._entries)

    def display(self, path: Path) -> str:
        """Return ``path`` as the report renders it."""
        return display_path(path, self.root)

    def counts(self) -> dict[str, int]:
        """Return the number of entries per code."""
        return dict(sorted(Counter(e.code for e in self._entries).items()))

    def counts_by_severity(self, path_prefix: str | Path | None = None) -> dict[str, int]:
        """Return the number of entries per severity, optionally only for paths under the directory ``path_prefix``."""
        prefix = None if path_prefix is None else PurePosixPath(self.display(Path(path_prefix)))
        selected = (
            e for e in self._entries if prefix is None or PurePosixPath(self.display(e.path)).is_relative_to(prefix)
        )
        return dict(sorted(Counter(e.severity for e in selected).items()))

    def _in_text(self) -> list[Entry]:
        """Return the entries in the order of the text."""
        return self.entries

    def _line(self, entry: Entry) -> str:
        """Return an entry as the text shows it."""
        return f"{self.display(entry.path)}:{entry.line}: {entry.code} {entry.message}"

    def _payload(self) -> dict[str, object]:
        """Return what the JSON holds."""
        return {
            "entries": [e.to_dict() | {"path": self.display(e.path)} for e in self.entries],
            "counts": self.counts(),
            "counts_by_severity": self.counts_by_severity(),
        }

    def to_text(self) -> str:
        """Render one ``path:line: CODE message`` line per entry."""
        return "".join(f"{self._line(e)}\n" for e in self._in_text())

    def to_json(self) -> str:
        """Render the entries and their counts as JSON, ending with a newline."""
        return json.dumps(self._payload(), indent=2) + "\n"
