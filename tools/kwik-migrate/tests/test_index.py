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


def test_the_migrations_of_alembic_are_left_out(tmp_path: Path) -> None:
    """An environment of Alembic is one at the root, inside a package, or one of several below ``alembic``."""
    environments = ("alembic", "src/app/alembic", "tests/data/alembic/main")
    for environment in environments:
        write(tmp_path / environment / "env.py", "x = 1\n")
        write(tmp_path / environment / "versions/1_first.py", "x = 1\n")
    write(tmp_path / "old/alembic/versions/1_first.py", "x = 1\n")
    write(tmp_path / "src/app/models.py", "x = 1\n")
    # The tests of the project are inside what is read twice.
    index = ProjectIndex.build([tmp_path, tmp_path / "tests"], root=tmp_path, without_migrations=True)
    assert set(index.modules) == {"app.models"}
    where = "2 in {} (migrations of Alembic)"
    expected = ["1 in old/alembic (migrations of Alembic)", *map(where.format, sorted(environments))]
    assert sorted(index.left_out()) == sorted(expected)


def test_a_directory_is_not_left_out_for_its_name(tmp_path: Path) -> None:
    """Tests in a directory ``alembic`` are read, and an ``env.py`` or ``versions`` elsewhere is no migration."""
    names = ("tests/alembic/test_dates.py", "tests/env.py", "src/app/versions/first.py", "src/app/alembic.py")
    for name in names:
        write(tmp_path / name, "x = 1\n")
    index = ProjectIndex.build([tmp_path], root=tmp_path, without_migrations=True)
    assert set(index.modules) == {"tests.alembic.test_dates", "tests.env", "app.versions.first", "app.alembic"}
    assert index.left_out() == []


def test_what_the_excludes_leave_out_is_counted(tmp_path: Path) -> None:
    """Each pattern has the number of its Python files, without those that nobody would read."""
    names = ("app/made/a.py", "app/made/deep/b.py", "app/made/__pycache__/c.py", "app/made/d.txt", "app/old.py")
    for name in (*names, "app/new.py", ".venv/lib/e.py"):
        write(tmp_path / name, "x = 1\n")
    exclude = ["app/made/**", "app/old.py", "app/made/deep/**", "app/gone/**"]
    index = ProjectIndex.build([tmp_path], root=tmp_path, exclude=exclude)
    assert set(index.modules) == {"app.new"}
    assert index.left_out() == ["2 by `app/made/**`", "1 by `app/old.py`"]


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
