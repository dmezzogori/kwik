"""The ``convert`` command: it converts a project, writes the files that change, and reports the rest."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from kwik_migrate.convert import pipeline
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.diffs import unified_diff
from kwik_migrate.index import SRC_DIR
from kwik_migrate.report import Report
from kwik_migrate.writing import Rewrites

if TYPE_CHECKING:
    from pathlib import Path

    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.pipeline import ConvertResult
    from kwik_migrate.report import Entry

TESTS_LAST = frozenset({"CV010", "CV070"})
"""The codes whose entries in the tests come after all others in the text: there can be many, and they matter less."""
NO_FAMILY = "none"


class ConvertReport(Report):
    """
    The report of a conversion, with the numbers of what was done.

    It tells the code of the application from its tests: the code is what is below ``src``, or the whole project
    without such a directory, but for the directory of the tests and the ``conftest.py`` of the project.
    """

    def __init__(self, root: Path, config: Config, result: ConvertResult) -> None:
        """Take the entries and the numbers of ``result``."""
        super().__init__(root=root)
        self.extend(result.entries)
        self._stats, self._uncalled = result.stats, result.uncalled
        # The index follows a link to a directory that it starts from, and gives any other path as it stands.
        self._top, sources = root.resolve(), root / SRC_DIR
        self._sources = sources.resolve() if sources.is_dir() else self._top
        self._tests = (root / config.tests_path).resolve()
        self._conftest = self._top / "conftest.py"

    def is_source(self, path: Path) -> bool:
        """Return whether ``path`` is code of the application, or the project itself, for what is about all of it."""
        is_test = path.is_relative_to(self._tests) or path == self._conftest
        return path == self._top or (path.is_relative_to(self._sources) and not is_test)

    def counts_by_family(self, *, only_sources: bool = False) -> dict[str, dict[str, int]]:
        """Return the number of entries per family and severity; those without a family are under ``none``."""
        selected = (e for e in self._entries if not only_sources or self.is_source(e.path))
        counts: dict[str, dict[str, int]] = {}
        for (family, severity), count in sorted(Counter((e.family or NO_FAMILY, e.severity) for e in selected).items()):
            counts.setdefault(family, {})[severity] = count
        return counts

    def not_converted(self) -> list[str]:
        """Return the files that could not be read or rewritten: the others are converted and expect them to be."""
        return sorted({self.display(e.path) for e in self._entries if e.code == "PARSE"})

    def failed_reports(self) -> int:
        """Return how many parts of the report failed: it lacks their entries, and the other numbers are too low."""
        return sum(e.code == "REPORT" for e in self._entries)

    def numbers(self) -> dict[str, int]:
        """Return what was done and what is left; ``cv010`` and the names that end in ``_src`` leave out the tests."""
        severities = self.counts_by_severity()
        edits = Counter(e.family for e in self._entries if e.severity == "edit")
        in_sources = self.counts_by_family(only_sources=True).get("conversion", {}).get("edit", 0)
        return {
            "functions_converted": sum(stats.functions_converted for stats in self._stats.values()),
            "awaits_inserted_src": sum(s.awaits_inserted for path, s in self._stats.items() if self.is_source(path)),
            "cv010": sum(e.code == "CV010" and self.is_source(e.path) for e in self._entries),
            "conversion_edit_src": in_sources,
            "conversion_edit_tests": edits["conversion"] - in_sources,
            "prepare_edit": edits["prepare"],
            "blocking_edit": edits["blocking"],
            "test_edit": edits["test"],
            "review": severities.get("review", 0),
            "info": severities.get("info", 0),
            "uncalled": self._uncalled,
            "not_converted": len(self.not_converted()),
            "failed_reports": self.failed_reports(),
        }

    def summary(self) -> str:
        """Return the numbers in one line."""
        return " ".join(f"{name}={number}" for name, number in self.numbers().items())

    @override
    def _in_text(self) -> list[Entry]:
        return sorted(self.entries, key=lambda e: e.code in TESTS_LAST and not self.is_source(e.path))

    @override
    def _line(self, entry: Entry) -> str:
        fix = f"\n    fix: {entry.fix}" if entry.fix else ""
        return f"{self.display(entry.path)}:{entry.line}: {entry.code} [{entry.severity}] {entry.message}{fix}"

    @override
    def _payload(self) -> dict[str, object]:
        return super()._payload() | {
            "counts_by_family": self.counts_by_family(),
            "counts_by_family_src": self.counts_by_family(only_sources=True),
            "summary": self.numbers(),
        }


@dataclass(frozen=True)
class Conversion:
    """The conversion of a project, of which nothing is written yet."""

    report: ConvertReport
    diffs: dict[Path, str]
    """A unified diff of each file that changes."""
    files: Rewrites
    """Their new content."""
    unmatched: tuple[str, ...] = ()
    """What to say of each name in the settings that the project has not, and of another root than ``ROOT``."""
    left_out: tuple[str, ...] = ()
    """How many files each setting leaves out, and the migrations of Alembic."""


def convert_project(root: Path, config: Config) -> Conversion:
    """Convert the project at ``root`` without writing: every result and every diff is there, or an error."""
    result = pipeline.convert(root, config, Manifest.load(overlays=config.manifest_overlays))
    report = ConvertReport(root, config, result)
    converted = {path: source.encode(result.encodings[path]) for path, source in result.sources.items()}
    diffs = {path: unified_diff(result.parsed[path], data, report.display(path)) for path, data in converted.items()}
    return Conversion(report, diffs, Rewrites(result.parsed, converted), result.unmatched, result.left_out)
