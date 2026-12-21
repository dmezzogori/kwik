"""
Tests for `scripts/swap_next.py`, which turns the tree into the 2.0 tree, and for the rule the 2.0 modules follow.

The 2.0 request stack is built in `kwik._next` next to the 1.x modules it replaces, so a module in `kwik._next` must
not import the module its swapped copy replaces: after the swap that import would be the module importing itself.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWAP_SCRIPT = ROOT / "scripts" / "swap_next.py"
NEXT_SOURCE = ROOT / "src" / "kwik" / "_next"
SWAPPED_IMPORTS = (
    "kwik",
    "kwik.api",
    "kwik.auth",
    "kwik.crud",
    "kwik.dependencies",
    "kwik.security",
    "kwik.testing",
    "kwik.testing.fixtures",
)


def canonical_module(path: Path, next_root: Path) -> str:
    """Return the module a file under `kwik/_next` replaces once swapped: `_next/x/y.py` is `kwik.x.y`."""
    parts = list(path.relative_to(next_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(["kwik", *parts])


def imported_modules(tree: ast.Module, package: str) -> set[str]:
    """
    Return every module an import in `tree` loads, relative imports resolved against `package`.

    `from a import b` counts `a` and `a.b`, since `b` may be a submodule.
    """
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*base_parts, node.module] if node.module else base_parts)
            else:
                base = node.module or ""
            modules.add(base)
            modules.update(f"{base}.{alias.name}" for alias in node.names)
    return modules


def same_path_imports(next_root: Path) -> list[str]:
    """Name each file under `next_root` that imports the module it replaces once swapped."""
    found: list[str] = []
    for path in sorted(next_root.rglob("*.py")):
        canonical = canonical_module(path, next_root)
        own = ".".join(["kwik", "_next", *canonical.split(".")[1:]])
        package = own if path.name == "__init__.py" else own.rpartition(".")[0]
        if canonical in imported_modules(ast.parse(path.read_text("utf-8")), package):
            found.append(f"{path.relative_to(next_root)} imports {canonical}")
    return found


def run_swap(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the swap script with `args` from `cwd`, failing on a non-zero exit."""
    return subprocess.run(  # noqa: S603 - the interpreter and the script path are this checkout's own
        [sys.executable, str(SWAP_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def write(path: Path, text: str) -> None:
    """Write `text` to `path`, creating its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def test_no_same_path_imports() -> None:
    """No module of `kwik._next` imports the 1.x module its swapped copy replaces."""
    assert same_path_imports(NEXT_SOURCE) == []


def test_same_path_import_check_finds_each_form(tmp_path: Path) -> None:
    """The check reports absolute, `from` and relative imports of the replaced module, and nothing else."""
    write(tmp_path / "__init__.py", "from kwik import api\n")
    write(tmp_path / "crud" / "__init__.py", "import kwik.database\nfrom kwik.crud._query import sort_query\n")
    write(tmp_path / "crud" / "autocrud.py", "import kwik.crud.autocrud\n")
    write(tmp_path / "crud" / "users.py", "from kwik.crud import users\n")
    write(tmp_path / "crud" / "roles.py", "from ...crud import roles\n")
    write(tmp_path / "crud" / "context.py", "from . import autocrud\nfrom kwik.crud._query import sort_query\n")
    assert same_path_imports(tmp_path) == [
        "__init__.py imports kwik",
        "crud/autocrud.py imports kwik.crud.autocrud",
        "crud/roles.py imports kwik.crud.roles",
        "crud/users.py imports kwik.crud.users",
    ]


def test_swapped_tree_imports(tmp_path: Path) -> None:
    """A swapped copy of the working tree imports kwik's public packages from its own sources."""
    swapped = tmp_path / "swapped"
    run_swap("--into", str(swapped), cwd=ROOT)
    source = swapped / "src"
    environment = {**os.environ, "PYTHONPATH": str(source)}
    script = f"import {', '.join(SWAPPED_IMPORTS)}; print(kwik.__file__)"
    result = subprocess.run(  # noqa: S603 - the interpreter and the import list are this test's own
        [sys.executable, "-c", script],
        cwd=swapped,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(result.stdout.strip()).is_relative_to(source)


def test_swap_on_a_miniature_tree(tmp_path: Path) -> None:
    """In place, the `_next` files replace their counterparts, the root conftest is installed and `_next` is gone."""
    write(tmp_path / "src" / "kwik" / "__init__.py", "")
    write(tmp_path / "src" / "kwik" / "a.py", "VALUE = 1\n")
    write(tmp_path / "src" / "kwik" / "b.py", "SHARED = 1\n")
    write(tmp_path / "src" / "kwik" / "_next" / "__init__.py", "")
    write(tmp_path / "src" / "kwik" / "_next" / "a.py", "from kwik._next.c import VALUE\n")
    write(tmp_path / "src" / "kwik" / "_next" / "c.py", "VALUE = 2\n")
    write(tmp_path / "tests" / "__init__.py", "")
    write(tmp_path / "tests" / "conftest.py", "OLD_ROOT = True\n")
    write(tmp_path / "tests" / "test_a.py", "def test_a(): pass\n")
    write(tmp_path / "tests" / "test_gone.py", "def test_gone(): pass\n")
    write(tmp_path / "tests" / "_next" / "__init__.py", "")
    write(tmp_path / "tests" / "_next" / "test_a.py", "from tests._next.support import x\n")
    write(tmp_path / "tests" / "_next" / "conftest.py", "EXPAND_ONLY = True\n")
    write(tmp_path / "tests" / "_next" / "root_conftest.py", "from tests._next.support import *\n")
    write(tmp_path / "tests" / "_next" / "support.py", "x = 1\n")
    write(
        tmp_path / "tests" / "_next" / "DROPPED_TESTS.toml", '[dropped]\n[remove]\n"tests/test_gone.py" = "r"\n[keep]\n'
    )
    write(tmp_path / "scripts" / "swap_next.py", "")
    write(tmp_path / "tests" / "test_swap_next.py", "")

    run_swap("--in-place", cwd=tmp_path)

    kwik = tmp_path / "src" / "kwik"
    tests = tmp_path / "tests"
    assert (kwik / "a.py").read_text("utf-8") == "from kwik.c import VALUE\n"
    assert (kwik / "b.py").read_text("utf-8") == "SHARED = 1\n"
    assert (kwik / "c.py").read_text("utf-8") == "VALUE = 2\n"
    assert not (kwik / "_next").exists()
    assert (tests / "test_a.py").read_text("utf-8") == "from tests.support import x\n"
    assert (tests / "support.py").read_text("utf-8") == "x = 1\n"
    assert (tests / "conftest.py").read_text("utf-8") == "from tests.support import *\n"
    assert not (tests / "test_gone.py").exists()
    assert not (tests / "_next").exists()
    assert not (tests / "root_conftest.py").exists()
    assert not (tests / "DROPPED_TESTS.toml").exists()
    assert not (tmp_path / "scripts" / "swap_next.py").exists()
    assert not (tests / "test_swap_next.py").exists()
    for path in tmp_path.rglob("*"):
        assert "_next" not in path.name
        if path.is_file():
            assert "_next" not in path.read_text("utf-8"), path


def test_swap_without_next_package_is_a_no_op(tmp_path: Path) -> None:
    """Without `src/kwik/_next` the swap changes nothing and succeeds."""
    write(tmp_path / "src" / "kwik" / "a.py", "VALUE = 1\n")
    write(tmp_path / "scripts" / "swap_next.py", "")

    result = run_swap("--in-place", cwd=tmp_path)

    assert (tmp_path / "src" / "kwik" / "a.py").read_text("utf-8") == "VALUE = 1\n"
    assert (tmp_path / "scripts" / "swap_next.py").exists()
    assert "nothing to swap" in result.stdout
