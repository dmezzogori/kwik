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


def test_paths_rendered_relative_to_root(tmp_path: Path) -> None:
    """With a root, text and JSON give paths relative to it, posix-style; a path outside it stays absolute."""
    root = tmp_path / "project"
    outside = tmp_path / "elsewhere" / "x.py"
    report = Report(root=root)
    report.add(Entry("LZ001", root / "src" / "app" / "models.py", LAZY_LINE, "lazy"))
    report.add(Entry("LZ011", outside, CHAIN_LINE, "recorded"))
    assert report.to_text().splitlines() == [
        f"{outside.as_posix()}:{CHAIN_LINE}: LZ011 recorded",
        f"src/app/models.py:{LAZY_LINE}: LZ001 lazy",
    ]
    paths = [e["path"] for e in json.loads(report.to_json())["entries"]]
    assert paths == [outside.as_posix(), "src/app/models.py"]


def test_counts_by_severity_matches_path_components(tmp_path: Path) -> None:
    """A path prefix selects the entries under that directory, not every path sharing its leading characters."""
    report = Report(root=tmp_path)
    report.add(Entry("QY011", tmp_path / "src" / "app" / "a.py", CHAIN_LINE, "a", severity="edit"))
    report.add(Entry("QY013", tmp_path / "src" / "apple" / "b.py", CHAIN_LINE, "b", severity="review"))
    assert report.counts_by_severity("src/app") == {"edit": 1}
    assert report.counts_by_severity(tmp_path / "src" / "app") == {"edit": 1}
    assert report.counts_by_severity("src") == {"edit": 1, "review": 1}


def test_json_ends_with_a_newline() -> None:
    """The JSON rendering ends with a newline, as the text rendering does."""
    assert Report().to_json().endswith("}\n")


def test_family_is_part_of_the_order_and_of_the_json(tmp_path: Path) -> None:
    """An entry without a family renders it as null; the family orders entries that differ in nothing else."""
    path = tmp_path / "m.py"
    plain = Entry("QY011", path, CHAIN_LINE, "reason")
    tagged = Entry("QY011", path, CHAIN_LINE, "reason", family="test")
    report = Report()
    report.extend([tagged, plain])
    assert report.entries == [plain, tagged]
    assert [e["family"] for e in json.loads(report.to_json())["entries"]] == [None, "test"]
    assert report.to_text() == f"{path.as_posix()}:{CHAIN_LINE}: QY011 reason\n" * 2
