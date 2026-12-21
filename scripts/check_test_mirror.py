"""
Check that every 2.0 test file ports every test of the 1.x test file it mirrors.

Run from the repository root:

    python scripts/check_test_mirror.py

A file `tests/_next/<p>/test_x.py` mirrors `tests/<p>/test_x.py` when the latter exists. Its test node names (`test_a`,
`TestGroup::test_b`, nested classes included) must include each node name of the 1.x file, except the nodes
`tests/_next/DROPPED_TESTS.toml` lists, with a reason, under `[dropped]` as `"tests/<p>/test_x.py::TestGroup::test_b"`.
New tests may be added freely. Each `[dropped]` entry needs a non-empty reason and must name an existing 1.x test that
its port leaves out. Exits with status 1, naming each missing node and each invalid entry, when either is found.
"""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from pathlib import Path, PurePosixPath

TESTS = Path("tests")
NEXT_TESTS = TESTS / "_next"
DROPPED_TESTS = NEXT_TESTS / "DROPPED_TESTS.toml"
TEST_FILE_PATTERN = "test_*.py"
TEST_PREFIX = "test"
CLASS_PREFIX = "Test"
NODE_SEPARATOR = "::"
INCOMPLETE = 1
DROPPED_TABLE = "dropped"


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


def dropped_entries(root: Path) -> dict[str, object]:
    """Return the `[dropped]` table of `DROPPED_TESTS.toml`, empty when the file does not exist."""
    path = root / DROPPED_TESTS
    if not path.is_file():
        return {}
    table = tomllib.loads(path.read_text("utf-8")).get(DROPPED_TABLE, {})
    return table if isinstance(table, dict) else {"": "[dropped] is not a table"}


def dropped_entry_problem(root: Path, node_id: str, reason: object) -> str | None:
    """Return what is wrong with the `[dropped]` entry `node_id = reason`, or None when it is valid."""
    if not isinstance(reason, str) or not reason.strip():
        return "it needs a non-empty reason"
    path_text, separator, node = node_id.partition(NODE_SEPARATOR)
    path = PurePosixPath(path_text)
    if not separator or not node or path.as_posix() != path_text or ".." in path.parts or path.is_absolute():
        return "it must be tests/<path>/test_x.py::<test>"
    original = root / path
    if path.parts[:1] != (TESTS.name,) or path.parts[1:2] == (NEXT_TESTS.name,) or not original.is_file():
        return "no such 1.x test file"
    if node not in node_names(original):
        return "it names no test of the file"
    port = root / NEXT_TESTS / path.relative_to(TESTS.name)
    if port.is_file() and node in node_names(port):
        return "the test is ported; remove the entry"
    return None


def invalid_dropped_entries(root: Path) -> list[str]:
    """Describe each invalid `[dropped]` entry."""
    return [
        f"invalid [dropped] entry {node_id!r}: {problem}"
        for node_id, reason in sorted(dropped_entries(root).items())
        if (problem := dropped_entry_problem(root, node_id, reason)) is not None
    ]


def missing_nodes(root: Path) -> list[str]:
    """Return the id of each 1.x test node that its mirrored 2.0 file neither ports nor lists as dropped."""
    dropped = set(dropped_entries(root))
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
    root = Path.cwd()
    if not ((root / "src" / "kwik").is_dir() and (root / TESTS).is_dir()):
        msg = f"check_test_mirror: run from the repository root: {root} has no src/kwik or no tests directory"
        raise SystemExit(msg)
    problems = invalid_dropped_entries(root)
    problems += [f"not ported and not listed under [dropped]: {node_id}" for node_id in missing_nodes(root)]
    for problem in problems:
        print(problem)
    return INCOMPLETE if problems else 0


if __name__ == "__main__":
    sys.exit(main())
