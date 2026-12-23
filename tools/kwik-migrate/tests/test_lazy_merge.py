"""Tests for merging recorded lazy loads into the static analysis."""

import json
from pathlib import Path

import pytest
from kwik_migrate.cli import main
from kwik_migrate.index import ProjectIndex
from kwik_migrate.prepare.lazy_static import analyse, merge_recorded

from .conftest import write

USAGE_ERROR = 2
SHELF_LOADS = 2
FIRST_LINE = 4
OTHER_LINE = 5
LATER_LINE = 9
IDENTITY_COUNTS = ((1, 2), (1, 4), (3, 10))
CLASSES_MEDIAN, CLASSES_P95 = 1, 3
OBJECTS_MEDIAN, OBJECTS_P95 = 4, 10


def _relationship(model: str, attribute: str, line: int, nodeid: str = "t.py::a") -> dict[str, object]:
    return {
        "kind": "relationship",
        "model": model,
        "owner": model,
        "attribute": attribute,
        "path": "t.py",
        "line": line,
        "nodeid": nodeid,
    }


def _column(attribute: str, line: int) -> dict[str, object]:
    return {
        "kind": "column",
        "model": "app.models.Author",
        "owner": "app.models.Author",
        "attribute": attribute,
        "path": "t.py",
        "line": line,
        "nodeid": "t.py::c",
    }


def test_merge_marks_exercised_and_unknown(lazy_project: Path) -> None:
    """A recorded static relationship is LZ010, a recorded unknown one is LZ011."""
    rels, _ = analyse(ProjectIndex.build([lazy_project / "src"], root=lazy_project))
    recorded = [
        {
            "kind": "relationship",
            "model": "app.models.Book",
            "owner": "app.models.Book",
            "attribute": "shelf",
            "path": "t.py",
            "line": 4,
            "nodeid": "t.py::a",
        },
        {
            "kind": "relationship",
            "model": "ext.Other",
            "owner": "ext.Other",
            "attribute": "x",
            "path": "t.py",
            "line": 5,
            "nodeid": "t.py::b",
        },
    ]
    assert merge_recorded(rels, recorded).counts() == {"LZ010": 1, "LZ011": 1}


@pytest.mark.parametrize(("imports", "recorded"), [("app", "src.app"), ("src.app", "app"), ("src.app", "src.app")])
def test_a_class_that_the_tests_import_by_another_name(tmp_path: Path, imports: str, recorded: str) -> None:
    """Tests may import ``src/app`` as ``src.app`` where the code says ``app``, or the other way round."""
    book = "class Book(Base):\n    shelf: Mapped[Shelf] = relationship()\n"
    source = f"from {imports}.base import Base\nfrom sqlalchemy.orm import Mapped, relationship\n{book}"
    write(tmp_path / "src/app/models.py", source)
    write(tmp_path / "src/app/base.py", "Base = 1\n")
    rels, _ = analyse(ProjectIndex.build([tmp_path / "src"], root=tmp_path))
    assert [rel.model for rel in rels] == [f"{imports}.models.Book"]
    load = _relationship(f"{recorded}.models.Book", "shelf", FIRST_LINE)
    assert merge_recorded(rels, [load]).counts() == {"LZ010": 1}


def test_exercised_relationship_reports_count_and_first_call_site(lazy_project: Path) -> None:
    """LZ010 sits on the relationship declaration and gives the load count and the earliest call site."""
    rels, _ = analyse(ProjectIndex.build([lazy_project / "src"], root=lazy_project))
    recorded = [
        _relationship("app.models.Book", "shelf", LATER_LINE),
        _relationship("app.models.Book", "shelf", FIRST_LINE),
    ]
    [entry] = merge_recorded(rels, recorded).entries
    shelf = next(r for r in rels if r.attribute == "shelf")
    assert (entry.code, entry.path, entry.line, entry.severity) == ("LZ010", shelf.path, shelf.line, "info")
    assert f"{SHELF_LOADS} times" in entry.message
    assert f"t.py:{FIRST_LINE}" in entry.message


def test_subclass_instance_matches_declaring_class(lazy_project: Path) -> None:
    """A load on a subclass instance matches the relationship through its declaring class (``owner``)."""
    rels, _ = analyse(ProjectIndex.build([lazy_project / "src"], root=lazy_project))
    record = _relationship("app.models.Book", "author", FIRST_LINE) | {"model": "app.models.RareBook"}
    assert merge_recorded(rels, [record]).counts() == {"LZ010": 1}


def test_column_loads_grouped_and_identity_map_summarised() -> None:
    """Column loads are grouped by model and attribute; identity-map records yield one summary entry."""
    identity = [
        {"kind": "identity_map", "classes": classes, "objects": objects, "nodeid": "t.py::r"}
        for classes, objects in IDENTITY_COUNTS
    ]
    recorded = [_column("name", OTHER_LINE), _column("name", FIRST_LINE), _column("id", FIRST_LINE), *identity]
    report = merge_recorded([], recorded)
    assert report.counts() == {"LZ012": 2, "LZ013": 1}
    name = next(e for e in report.entries if e.code == "LZ012" and "name" in e.message)
    assert (name.line, name.severity) == (FIRST_LINE, "review")
    summary = next(e for e in report.entries if e.code == "LZ013")
    assert f"classes median {CLASSES_MEDIAN}, p95 {CLASSES_P95}" in summary.message
    assert f"objects median {OBJECTS_MEDIAN}, p95 {OBJECTS_P95}" in summary.message


def test_malformed_records_are_ignored() -> None:
    """Records that are not objects or lack the fields of their kind are skipped."""
    recorded = [42, {"kind": "relationship"}, {"kind": "something-else"}, {"kind": "identity_map"}]
    assert merge_recorded([], recorded).counts() == {}


def test_cli_merges_recorded_files(lazy_project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--recorded GLOB`` merges every matching file into the report."""
    (tmp_path / "rec.json.gw0").write_text(json.dumps([_relationship("app.models.Book", "shelf", FIRST_LINE)]))
    (tmp_path / "rec.json.gw1").write_text(json.dumps([_relationship("ext.Other", "x", OTHER_LINE)]))
    args = ["prepare", "lazy-loads", str(lazy_project / "src"), "--format", "json"]
    assert main([*args, "--recorded", str(tmp_path / "rec.json*")]) == 0
    counts = json.loads(capsys.readouterr().out)["counts"]
    assert (counts["LZ010"], counts["LZ011"]) == (1, 1)


def test_cli_recorded_without_match_is_usage_error(lazy_project: Path, tmp_path: Path) -> None:
    """A ``--recorded`` pattern matching no file is a usage error."""
    args = ["prepare", "lazy-loads", str(lazy_project / "src"), "--recorded", str(tmp_path / "none*.json")]
    assert main(args) == USAGE_ERROR


def test_cli_recorded_invalid_json_is_usage_error(lazy_project: Path, tmp_path: Path) -> None:
    """A recorded file that is not a JSON list is a usage error."""
    (tmp_path / "rec.json").write_text("{not json")
    args = ["prepare", "lazy-loads", str(lazy_project / "src"), "--recorded", str(tmp_path / "rec.json")]
    assert main(args) == USAGE_ERROR


def test_recorder_errors_reported() -> None:
    """Error records become one LZ014 review entry per distinct message, so a broken recording is visible."""
    error = {"kind": "error", "message": "ValueError: boom", "nodeid": "t.py::a"}
    report = merge_recorded([], [error, error | {"nodeid": "t.py::b"}, {"kind": "error"}])
    [entry] = report.entries
    assert (entry.code, entry.severity) == ("LZ014", "review")
    assert "ValueError: boom" in entry.message
    assert f"{SHELF_LOADS} times" in entry.message


def test_recorded_absolute_call_sites_line_up_with_static_paths(lazy_project: Path) -> None:
    """Absolute recorded call sites are rendered relative to the root, as the static entries are."""
    root = lazy_project.resolve()
    rels, static = analyse(ProjectIndex.build([lazy_project / "src"], root=lazy_project))
    call_site = str(root / "tests" / "test_books.py")
    recorded = [
        _relationship("app.models.Book", "shelf", FIRST_LINE) | {"path": call_site},
        _relationship("ext.Other", "x", OTHER_LINE) | {"path": call_site},
    ]
    report = merge_recorded(rels, recorded, root=lazy_project)
    lines = report.to_text().splitlines()
    assert f"tests/test_books.py:{OTHER_LINE}: LZ011 " in "\n".join(lines)
    exercised = next(line for line in lines if " LZ010 " in line)
    assert exercised.startswith("src/app/models.py:")
    assert exercised.endswith(f"first at tests/test_books.py:{FIRST_LINE}")
    assert all(line.startswith("src/app/models.py:") for line in static.to_text().splitlines())
