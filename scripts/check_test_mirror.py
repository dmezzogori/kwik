"""
Check that every 2.0 test file ports every test of the 1.x test file it mirrors.

Run from the repository root:

    python scripts/check_test_mirror.py

A file `tests/_next/<p>/test_x.py` mirrors `tests/<p>/test_x.py` when the latter exists. Its test node names (`test_a`,
`TestGroup::test_b`, nested classes included) must include each node name of the 1.x file, except the nodes
`tests/_next/DROPPED_TESTS.toml` lists, with a reason, under `[dropped]` as `"tests/<p>/test_x.py::TestGroup::test_b"`.
New tests may be added freely. Exits with status 1 and names each missing node when a port is incomplete.
"""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from pathlib import Path

TESTS = Path("tests")
NEXT_TESTS = TESTS / "_next"
DROPPED_TESTS = NEXT_TESTS / "DROPPED_TESTS.toml"
TEST_FILE_PATTERN = "test_*.py"
TEST_PREFIX = "test"
CLASS_PREFIX = "Test"
NODE_SEPARATOR = "::"
INCOMPLETE = 1


def collect_nodes(body: list[ast.stmt], prefix: tuple[str, ...] = ()) -> set[str]:
    """Return the test node names the statements define: test functions, and the tests of `Test` classes."""
    nodes: set[str] = set()
    for statement in body:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef) and statement.name.startswith(TEST_PREFIX):
            nodes.add(NODE_SEPARATOR.join((*prefix, statement.name)))
        elif isinstance(statement, ast.ClassDef) and statement.name.startswith(CLASS_PREFIX):
            nodes |= collect_nodes(statement.body, (*prefix, statement.name))
    return nodes


def node_names(path: Path) -> set[str]:
    """Return the test node names of the test file at `path`."""
    return collect_nodes(ast.parse(path.read_text("utf-8"), filename=str(path)).body)


def dropped_nodes(root: Path) -> set[str]:
    """Return the node ids `DROPPED_TESTS.toml` lists under `[dropped]`, or none when the file does not exist."""
    path = root / DROPPED_TESTS
    if not path.is_file():
        return set()
    return set(tomllib.loads(path.read_text("utf-8")).get("dropped", {}))


def missing_nodes(root: Path) -> list[str]:
    """Return the id of each 1.x test node that its mirrored 2.0 file neither ports nor lists as dropped."""
    dropped = dropped_nodes(root)
    missing: list[str] = []
    next_tests = root / NEXT_TESTS
    if not next_tests.is_dir():
        return missing
    for port in sorted(next_tests.rglob(TEST_FILE_PATTERN)):
        relative = port.relative_to(next_tests)
        original = root / TESTS / relative
        if not original.is_file():
            continue
        prefix = (TESTS / relative).as_posix()
        ported = node_names(port)
        for node in sorted(node_names(original) - ported):
            node_id = f"{prefix}{NODE_SEPARATOR}{node}"
            if node_id not in dropped:
                missing.append(node_id)
    return missing


def main(argv: list[str] | None = None) -> int:
    """Report each 1.x test node a mirrored 2.0 file lacks; exit 1 if there is one."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.parse_args(argv)
    missing = missing_nodes(Path.cwd())
    for node_id in missing:
        print(f"not ported and not listed under [dropped]: {node_id}")
    return INCOMPLETE if missing else 0


if __name__ == "__main__":
    sys.exit(main())
