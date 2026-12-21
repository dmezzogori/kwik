"""Tests for the report-code table."""

from pathlib import Path

from kwik_migrate.convert import codes
from kwik_migrate.convert.codes import CODES, FAMILIES, SEVERITIES

LINE = 7
NUMBERS = {
    "CV": [1, 10, 20, 21, 22, 23, 24, 25, 26, *range(30, 46), 50, 51, 52, 53, 54, 55, 56, 61, 70, 71, 72, 80, 81, 82]
}


def test_every_code_has_severity_family_unit() -> None:
    """Each row of the table is complete."""
    for code, spec in CODES.items():
        assert spec.severity in SEVERITIES, code
        assert spec.family in FAMILIES, code
        assert spec.unit, code
        assert spec.summary, code


def test_the_table_holds_exactly_the_known_codes() -> None:
    """No code is missing or added."""
    assert list(CODES) == [f"{prefix}{number:03}" for prefix, numbers in NUMBERS.items() for number in numbers]


def test_entry_takes_severity_and_family_from_the_table(tmp_path: Path) -> None:
    """An entry is created from a code, a place and a message."""
    path = tmp_path / "m.py"
    entry = codes.entry("CV070", path, LINE, "time.sleep in an async function", fix="use run_blocking")
    assert (entry.code, entry.path, entry.line, entry.message) == (
        "CV070",
        path,
        LINE,
        "time.sleep in an async function",
    )
    assert (entry.severity, entry.family, entry.fix) == ("edit", "blocking", "use run_blocking")
    assert codes.entry("CV038", path, LINE, "read").family == "prepare"
