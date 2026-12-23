"""Tests for the project indexer."""

from pathlib import Path

import pytest
from kwik_migrate.index import ProjectIndex

from .conftest import write


def test_src_layout_and_sibling_tests_naming(tmp_path: Path) -> None:
    """Files under src/<pkg> are named from src; other files from the root."""
    write(tmp_path / "src/app/models.py", "x = 1\n")
    write(tmp_path / "tests/api/test_x.py", "y = 1\n")
    index = ProjectIndex.build([tmp_path / "src", tmp_path / "tests"], root=tmp_path)
    assert {"app.models", "tests.api.test_x"} <= set(index.modules)


def test_default_excludes(tmp_path: Path) -> None:
    """Virtual environments and dependency directories are skipped."""
    write(tmp_path / ".venv/lib/site-packages/pkg/m.py", "z = 1\n")
    write(tmp_path / "node_modules/x/m.py", "z = 1\n")
    write(tmp_path / "app.py", "z = 1\n")
    assert set(ProjectIndex.build([tmp_path], root=tmp_path).modules) == {"app"}


def test_unparseable_file_is_reported_not_fatal(tmp_path: Path) -> None:
    """A syntax error becomes a PARSE entry and indexing continues."""
    write(tmp_path / "bad.py", "def f(:\n")
    write(tmp_path / "good.py", "y = 2\n")
    index = ProjectIndex.build([tmp_path], root=tmp_path)
    assert "good" in index.modules
    assert [e.code for e in index.parse_errors] == ["PARSE"]


@pytest.mark.parametrize(
    "source", [b"name = '\xe9\xff'\n", b"# -*- coding: nope -*-\nx = 1\n"], ids=["no coding line", "unknown cookie"]
)
def test_undecodable_file_is_reported_not_fatal(tmp_path: Path, source: bytes) -> None:
    """A file that cannot be decoded becomes a PARSE entry and indexing continues."""
    (tmp_path / "bad.py").write_bytes(source)
    write(tmp_path / "good.py", "y = 2\n")
    index = ProjectIndex.build([tmp_path], root=tmp_path)
    assert "good" in index.modules
    assert [(e.code, e.path) for e in index.parse_errors] == [("PARSE", tmp_path / "bad.py")]


def test_file_that_libcst_cannot_read_is_reported_not_fatal(tmp_path: Path) -> None:
    """Python reads a lambda in parentheses right after a keyword, and LibCST raises an error of its own for it."""
    write(tmp_path / "bad.py", "def f():\n    return(lambda: 1)\n")
    write(tmp_path / "good.py", "y = 2\n")
    index = ProjectIndex.build([tmp_path], root=tmp_path)
    assert "good" in index.modules
    [entry] = index.parse_errors
    assert (entry.code, entry.path) == ("PARSE", tmp_path / "bad.py")
    assert "`return (lambda: 1)`" in entry.message


def test_relative_paths_with_absolute_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Relative search paths are named the same as absolute ones."""
    write(tmp_path / "src/app/__init__.py", "")
    write(tmp_path / "src/app/m.py", "x = 1\n")
    monkeypatch.chdir(tmp_path)
    index = ProjectIndex.build([Path("src")], root=tmp_path)
    assert set(index.modules) == {"app", "app.m"}


def test_duplicate_module_name_keeps_first_and_reports_the_other(tmp_path: Path) -> None:
    """A second file with the same dotted name is reported, not silently dropped."""
    first = write(tmp_path / "src/app/m.py", "x = 1\n")
    second = write(tmp_path / "app/m.py", "x = 2\n")
    index = ProjectIndex.build([tmp_path / "src", tmp_path / "app"], root=tmp_path)
    assert index.modules["app.m"].path == first
    assert [(e.code, e.path) for e in index.parse_errors] == [("PARSE", second)]
    assert "duplicate module name" in index.parse_errors[0].message
