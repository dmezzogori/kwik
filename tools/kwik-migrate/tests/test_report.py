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


def test_entries_at_the_same_site_are_ordered_by_message_and_severity(tmp_path: Path) -> None:
    """Entries with the same path, line and code are ordered by message, then severity, whatever the insertion order."""
    path = tmp_path / "m.py"
    entries = [
        Entry("QY011", path, CHAIN_LINE, "second reason", severity="edit"),
        Entry("QY011", path, CHAIN_LINE, "first reason", severity="review"),
        Entry("QY011", path, CHAIN_LINE, "first reason", severity="edit"),
    ]
    forward, backward = Report(), Report()
    forward.extend(entries)
    backward.extend(reversed(entries))
    expected = [("first reason", "edit"), ("first reason", "review"), ("second reason", "edit")]
    assert [(e.message, e.severity) for e in forward.entries] == expected
    assert forward.to_text() == backward.to_text()
    assert forward.to_json() == backward.to_json()
