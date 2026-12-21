"""Tests for the report model."""

import json
from pathlib import Path

from kwik_migrate.report import Entry, Report

LAZY_LINE = 9
CHAIN_LINE = 3


def test_entries_sorted_rendered_and_counted(tmp_path: Path) -> None:
    """Entries are ordered by path, rendered as text and counted by code and severity."""
    report = Report()
    report.add(Entry("LZ001", tmp_path / "b.py", LAZY_LINE, "lazy relationship"))
    report.add(Entry("QY010", tmp_path / "a.py", CHAIN_LINE, "chain not terminated", severity="edit"))
    assert [e.code for e in report.entries] == ["QY010", "LZ001"]
    assert report.to_text().splitlines()[0].endswith("a.py:3: QY010 chain not terminated")
    assert report.counts() == {"LZ001": 1, "QY010": 1}
    assert report.counts_by_severity() == {"edit": 1, "review": 1}
    assert json.loads(report.to_json())["counts"] == {"LZ001": 1, "QY010": 1}
