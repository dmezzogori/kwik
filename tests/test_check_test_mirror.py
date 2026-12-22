"""
Tests for `scripts/check_test_mirror.py`, which checks that each 2.0 test file ports every test of its 1.x file.

A file `tests/_next/<p>/test_x.py` mirrors `tests/<p>/test_x.py`: it holds every test node of the 1.x file, except
the ones `tests/_next/DROPPED_TESTS.toml` lists under `[dropped]` with a reason. With `--all`, every 1.x test file has
such a port or is listed there under `[remove]` or `[keep]`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIRROR_SCRIPT = ROOT / "scripts" / "check_test_mirror.py"
FAILED = 1
# A 1.x test file without a port.
UNPORTED = "tests/crud/test_unported.py"

SYNC_TESTS = """
def test_top():
    pass


class TestGroup:
    def test_one(self):
        pass

    def helper(self):
        pass

    class TestInner:
        def test_deep(self):
            pass


def helper():
    pass
"""

NESTED_TESTS = """
if condition:
    def test_if():
        pass
else:
    def test_else():
        pass

try:
    import thing
except ImportError:
    class TestFallback:
        with context:
            def test_with(self):
                pass

    def test_except():
        pass
finally:
    if condition:
        def test_finally():
            pass
"""

COMPLETE_PORT = """
async def test_top():
    pass


class TestGroup:
    async def test_one(self):
        pass

    class TestInner:
        async def test_deep(self):
            pass

    async def test_new(self):
        pass
"""

PORT_WITHOUT_DEEP = """
async def test_top():
    pass


class TestGroup:
    async def test_one(self):
        pass
"""


def write(path: Path, text: str) -> None:
    """Write `text` to `path`, creating its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def make_tree(root: Path, port: str, dropped: str = "", removed: str = "", kept: str = "") -> None:
    """Write a 1.x test file, its port and a `DROPPED_TESTS.toml` whose tables hold `dropped`, `removed` and `kept`."""
    write(root / "src" / "kwik" / "__init__.py", "")
    write(root / "tests" / "crud" / "test_x.py", SYNC_TESTS)
    write(root / "tests" / "_next" / "crud" / "test_x.py", port)
    write(root / UNPORTED, "def test_alone():\n    pass\n")
    write(root / "tests" / "_next" / "crud" / "test_only_next.py", "async def test_new():\n    pass\n")
    tables = f"[dropped]\n{dropped}\n[remove]\n{removed}\n[keep]\n{kept}\n"
    write(root / "tests" / "_next" / "DROPPED_TESTS.toml", tables)


def run_check(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the mirror check with `arguments` from `cwd`."""
    return subprocess.run(  # noqa: S603 - the interpreter and the script path are this checkout's own
        [sys.executable, str(MIRROR_SCRIPT), *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_complete_port_passes(tmp_path: Path) -> None:
    """A port holding every 1.x test node, and new ones, passes; unported 1.x files are not checked."""
    make_tree(tmp_path, COMPLETE_PORT)
    result = run_check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_node_fails_and_is_named(tmp_path: Path) -> None:
    """A port that lacks a 1.x test node fails and names the node."""
    make_tree(tmp_path, PORT_WITHOUT_DEEP)
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert "tests/crud/test_x.py::TestGroup::TestInner::test_deep" in result.stdout


def test_dropped_node_with_reason_passes(tmp_path: Path) -> None:
    """A 1.x test node listed under `[dropped]` need not be ported."""
    make_tree(
        tmp_path,
        PORT_WITHOUT_DEEP,
        dropped='"tests/crud/test_x.py::TestGroup::TestInner::test_deep" = "covered by the async session tests"\n',
    )
    result = run_check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ('"tests/crud/test_x.py::TestGroup::TestInner::test_deep" = ""', "reason"),
        ('"tests/crud/test_x.py::TestGroup::TestInner::test_deep" = 1', "reason"),
        ('"tests/crud/test_missing.py::test_top" = "gone"', "no such 1.x test file"),
        ('"tests/crud/../crud/test_x.py::test_top" = "climbs"', "tests/<path>/test_x.py::<test>"),
        ('"tests/_next/crud/test_x.py::test_top" = "port"', "no such 1.x test file"),
        ('"tests/crud/test_x.py" = "no node"', "tests/<path>/test_x.py::<test>"),
        ('"tests::test_top" = "no file"', "no such 1.x test file"),
        ('"tests/crud/test_x.py::test_absent" = "never existed"', "names no test"),
        ('"tests/crud/test_x.py::test_top" = "ported anyway"', "is ported"),
    ],
)
def test_invalid_dropped_entry_fails(tmp_path: Path, entry: str, problem: str) -> None:
    """A `[dropped]` entry needs a reason and must name an existing 1.x test that the port leaves out."""
    make_tree(tmp_path, PORT_WITHOUT_DEEP, dropped=entry + "\n")
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert problem in result.stdout


def test_all_names_a_file_without_a_port(tmp_path: Path) -> None:
    """With `--all`, a 1.x test file that has no port and is in neither table fails, and only that one is named."""
    make_tree(tmp_path, COMPLETE_PORT)
    result = run_check(tmp_path, "--all")
    assert result.returncode == FAILED
    assert [line for line in result.stdout.splitlines() if ".py" in line] == [
        f"not ported and not listed under [remove] or [keep]: {UNPORTED}"
    ]


@pytest.mark.parametrize("table", ["removed", "kept"])
def test_all_passes_with_a_listed_file(tmp_path: Path, table: str) -> None:
    """With `--all`, a 1.x test file that the swap deletes, or that 2.0 runs as it is, needs no port."""
    make_tree(tmp_path, COMPLETE_PORT, **{table: f'"{UNPORTED}" = "a reason"\n'})
    result = run_check(tmp_path, "--all")
    assert result.returncode == 0, result.stdout + result.stderr


def test_all_passes_over_the_tests_of_the_swap(tmp_path: Path) -> None:
    """The tests that the swap deletes with its own scripts need no entry."""
    make_tree(tmp_path, COMPLETE_PORT, kept=f'"{UNPORTED}" = "a reason"\n')
    for name in ("test_swap_next.py", "test_check_test_mirror.py"):
        write(tmp_path / "tests" / name, "def test_swap():\n    pass\n")
    result = run_check(tmp_path, "--all")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        (f'"{UNPORTED}" = ""', "reason"),
        (f'"{UNPORTED}" = 1', "reason"),
        ('"tests/crud/test_missing.py" = "gone"', "no such 1.x test file"),
        ('"tests/crud/../crud/test_unported.py" = "climbs"', "tests/<path>/test_x.py"),
        ('"tests/_next/crud/test_only_next.py" = "2.0"', "no such 1.x test file"),
        ('"src/kwik/__init__.py" = "not a test"', "no such 1.x test file"),
        ('"tests/crud/test_x.py" = "ported anyway"', "is ported"),
    ],
)
def test_invalid_keep_entry_fails(tmp_path: Path, entry: str, problem: str) -> None:
    """A `[keep]` entry needs a reason and must name an existing 1.x test file without a port."""
    make_tree(tmp_path, COMPLETE_PORT, kept=entry + "\n")
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert "invalid [keep] entry" in result.stdout
    assert problem in result.stdout


def test_a_removed_file_cannot_have_a_port(tmp_path: Path) -> None:
    """A `[remove]` entry for a file with a port fails here already, not only at the swap."""
    make_tree(tmp_path, COMPLETE_PORT, removed='"tests/crud/test_x.py" = "a reason"\n')
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert "invalid [remove] entry 'tests/crud/test_x.py': the file is ported" in result.stdout


def test_files_with_the_other_name_pytest_collects_count(tmp_path: Path) -> None:
    """A file `x_test.py` is a test file too: its port has to be complete, and with `--all` it needs one."""
    make_tree(tmp_path, COMPLETE_PORT, kept=f'"{UNPORTED}" = "a reason"\n')
    write(tmp_path / "tests" / "crud" / "ported_test.py", "def test_a():\n    pass\n")
    write(tmp_path / "tests" / "_next" / "crud" / "ported_test.py", "")
    write(tmp_path / "tests" / "crud" / "alone_test.py", "def test_a():\n    pass\n")
    result = run_check(tmp_path, "--all")
    assert result.returncode == FAILED
    assert result.stdout.splitlines() == [
        "not ported and not listed under [dropped]: tests/crud/ported_test.py::test_a",
        "not ported and not listed under [remove] or [keep]: tests/crud/alone_test.py",
    ]


def test_tests_inside_other_statements_count(tmp_path: Path) -> None:
    """A test that is defined under an `if`, a `try` or a `with` is one that the port needs, at any depth."""
    make_tree(tmp_path, COMPLETE_PORT)
    write(tmp_path / "tests" / "crud" / "test_nested.py", NESTED_TESTS)
    write(tmp_path / "tests" / "_next" / "crud" / "test_nested.py", "def test_else():\n    pass\n")
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    nodes = [line.partition("::")[2] for line in result.stdout.splitlines()]
    assert nodes == ["TestFallback::test_with", "test_except", "test_finally", "test_if"]


def test_a_file_cannot_be_kept_and_removed(tmp_path: Path) -> None:
    """A file that the swap deletes is not one that 2.0 runs."""
    entry = f'"{UNPORTED}" = "a reason"\n'
    make_tree(tmp_path, COMPLETE_PORT, removed=entry, kept=entry)
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert "invalid [keep] entry" in result.stdout
    assert "[remove]" in result.stdout


def test_check_refuses_to_run_outside_the_repository_root(tmp_path: Path) -> None:
    """Run from a directory without `src/kwik` and `tests`, the check fails."""
    result = run_check(tmp_path)
    assert result.returncode == FAILED
    assert "repository root" in result.stderr


def test_repository_mirror_is_complete() -> None:
    """The ports in this checkout are complete, and every 1.x test file has one or is listed."""
    result = run_check(ROOT, "--all")
    assert result.returncode == 0, result.stdout + result.stderr
