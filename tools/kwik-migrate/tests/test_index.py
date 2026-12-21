"""Tests for the project indexer."""

from pathlib import Path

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
