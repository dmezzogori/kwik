"""Findings reported by the analysis commands."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from functools import total_ordering
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

Severity = Literal["edit", "review", "info"]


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

    def _key(self) -> tuple[str, int, str, str, str, str]:
        return (str(self.path), self.line, self.code, self.message, self.severity, self.fix or "")

    def __lt__(self, other: object) -> bool:
        """Order by ``(path, line, code, message, severity, fix)``."""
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
        }


class Report:
    """A collection of entries with text and JSON renderings."""

    def __init__(self) -> None:
        """Create an empty report."""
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

    def counts(self) -> dict[str, int]:
        """Return the number of entries per code."""
        return dict(sorted(Counter(e.code for e in self._entries).items()))

    def counts_by_severity(self, path_prefix: str | None = None) -> dict[str, int]:
        """Return the number of entries per severity, optionally only for paths starting with ``path_prefix``."""
        selected = (e for e in self._entries if path_prefix is None or str(e.path).startswith(path_prefix))
        return dict(sorted(Counter(e.severity for e in selected).items()))

    def to_text(self) -> str:
        """Render one ``path:line: CODE message`` line per entry."""
        return "".join(f"{e.path}:{e.line}: {e.code} {e.message}\n" for e in self.entries)

    def to_json(self) -> str:
        """Render the entries and their counts as JSON."""
        payload = {
            "entries": [e.to_dict() for e in self.entries],
            "counts": self.counts(),
            "counts_by_severity": self.counts_by_severity(),
        }
        return json.dumps(payload, indent=2)
