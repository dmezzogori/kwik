"""Tests for the report-code table."""

from pathlib import Path

from kwik_migrate.convert import codes
from kwik_migrate.convert.codes import CODES, FAMILIES, SEVERITIES

LINE = 7
EXPECTED = {
    "CV001": ("info", "conversion"),
    "CV010": ("review", "conversion"),
    "CV011": ("review", "conversion"),
    "CV020": ("edit", "conversion"),
    "CV021": ("review", "conversion"),
    "CV022": ("edit", "conversion"),
    "CV023": ("edit", "conversion"),
    "CV024": ("edit", "conversion"),
    "CV025": ("edit", "conversion"),
    "CV026": ("edit", "conversion"),
    "CV027": ("edit", "conversion"),
    "CV030": ("edit", "conversion"),
    "CV031": ("edit", "conversion"),
    "CV032": ("edit", "conversion"),
    "CV033": ("review", "conversion"),
    "CV034": ("edit", "conversion"),
    "CV035": ("edit", "conversion"),
    "CV036": ("review", "conversion"),
    "CV037": ("review", "conversion"),
    "CV038": ("review", "prepare"),
    "CV039": ("edit", "prepare"),
    "CV040": ("edit", "conversion"),
    "CV041": ("edit", "conversion"),
    "CV042": ("edit", "conversion"),
    "CV043": ("edit", "conversion"),
    "CV044": ("edit", "test"),
    "CV045": ("edit", "prepare"),
    "CV050": ("review", "test"),
    "CV051": ("edit", "test"),
    "CV052": ("edit", "test"),
    "CV053": ("review", "test"),
    "CV054": ("edit", "test"),
    "CV055": ("edit", "test"),
    "CV056": ("review", "test"),
    "CV061": ("edit", "test"),
    "CV070": ("edit", "blocking"),
    "CV071": ("edit", "blocking"),
    "CV072": ("edit", "conversion"),
    "CV073": ("edit", "blocking"),
    "CV074": ("edit", "blocking"),
    "CV080": ("edit", "conversion"),
    "CV081": ("edit", "test"),
    "CV082": ("review", "test"),
    "CV083": ("review", "test"),
}


def test_the_code_whose_entries_may_be_edits() -> None:
    """Its severity here is that of most of them, and the summary says when it is another one."""
    assert "an edit when" in CODES["CV021"].summary


def test_every_code_has_severity_family_unit() -> None:
    """Each row of the table is complete."""
    for code, spec in CODES.items():
        assert spec.severity in SEVERITIES, code
        assert spec.family in FAMILIES, code
        assert spec.unit, code
        assert spec.summary, code


def test_the_table_holds_exactly_the_known_codes() -> None:
    """No code is missing or added."""
    assert list(CODES) == list(EXPECTED)


def test_each_code_has_its_severity_and_family() -> None:
    """The severity decides what a user must do, the family how findings are counted."""
    assert {code: (spec.severity, spec.family) for code, spec in CODES.items()} == EXPECTED


def test_each_call_with_a_listener_has_an_entry() -> None:
    """Adding a listener, removing it and asking for it are one entry each, not one for the listener."""
    assert CODES["CV072"].unit == "per call"


def test_the_code_of_a_runner_says_that_it_may_be_there() -> None:
    """It is for one that is missing, for one that cannot be read, and for one with other settings."""
    assert CODES["CV043"].summary == (
        "no runner configured, one whose settings cannot be read, or one with other settings than the tasks"
    )
    assert CODES["CV043"].unit == "per runner, or per task without one"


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
