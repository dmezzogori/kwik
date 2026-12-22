"""
Check that every 2.0 test file ports every test of the 1.x test file it mirrors.

Run from the repository root:

    python scripts/check_test_mirror.py          # the ports there are
    python scripts/check_test_mirror.py --all    # also: every 1.x test file has a port or needs none

A file `tests/_next/<p>/test_x.py` mirrors `tests/<p>/test_x.py` when the latter exists. Its test node names (`test_a`,
`TestGroup::test_b`, nested classes included) must include each node name of the 1.x file, except the nodes
`tests/_next/DROPPED_TESTS.toml` lists, with a reason, under `[dropped]` as `"tests/<p>/test_x.py::TestGroup::test_b"`.
New tests may be added freely. Each `[dropped]` entry needs a non-empty reason and must name an existing 1.x test that
its port leaves out.

A 1.x test file needs no port when `DROPPED_TESTS.toml` lists it as `"tests/<p>/test_x.py"` under `[remove]`, since the
swap deletes it, or under `[keep]`, since it runs unchanged in 2.0, or when it tests the swap itself. Each `[keep]`
entry needs a non-empty reason and must name an existing 1.x test file that has no port and is not under `[remove]`.
A file under `[remove]` must not have a port either; the swap checks the rest of those entries.

Exits with status 1, naming each missing node, each file without a port and each invalid entry, when there is one.
"""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path, PurePath, PurePosixPath

from swap_next import SCAFFOLDING

TESTS = Path("tests")
NEXT_TESTS = TESTS / "_next"
DROPPED_TESTS = NEXT_TESTS / "DROPPED_TESTS.toml"
# The names of the files that pytest collects.
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
TEST_PREFIX = "test"
CLASS_PREFIX = "Test"
# The attributes of a compound statement that hold others: of an `if`, a `with`, a loop, a `try` and a `match`.
STATEMENT_BLOCKS = ("body", "orelse", "handlers", "finalbody", "cases")
NODE_SEPARATOR = "::"
INCOMPLETE = 1
DROPPED_TABLE = "dropped"
REMOVE_TABLE = "remove"
KEEP_TABLE = "keep"
NO_ORIGINAL = "no such 1.x test file"
PORTED = "the file is ported; remove the entry"


def collect_nodes(body: list[ast.AST], prefix: tuple[str, ...] = ()) -> set[str]:
    """
    Return the test node names the statements define: test functions, and the tests of `Test` classes.

    Those inside other statements, such as an `if`, count as well.
    """
    nodes: set[str] = set()
    for statement in body:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef) and statement.name.startswith(TEST_PREFIX):
            nodes.add(NODE_SEPARATOR.join((*prefix, statement.name)))
        elif isinstance(statement, ast.ClassDef) and statement.name.startswith(CLASS_PREFIX):
            nodes |= collect_nodes(statement.body, (*prefix, statement.name))
        elif not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for block in STATEMENT_BLOCKS:
                nodes |= collect_nodes(getattr(statement, block, []), prefix)
    return nodes


def node_names(path: Path) -> set[str]:
    """Return the test node names of the test file at `path`."""
    return collect_nodes(ast.parse(path.read_text("utf-8"), filename=str(path)).body)


def is_test_file(path: PurePath) -> bool:
    """Return whether pytest collects a file of this name."""
    return any(fnmatch(path.name, pattern) for pattern in TEST_FILE_PATTERNS)


def test_files(directory: Path) -> list[Path]:
    """Return the test files under `directory`."""
    return sorted(path for path in directory.rglob("*.py") if is_test_file(path))


def entries(root: Path, table_name: str) -> dict[str, object]:
    """Return a table of `DROPPED_TESTS.toml`, empty when it or the file does not exist."""
    path = root / DROPPED_TESTS
    if not path.is_file():
        return {}
    table = tomllib.loads(path.read_text("utf-8")).get(table_name, {})
    return table if isinstance(table, dict) else {"": f"[{table_name}] is not a table"}


def port_of(original: PurePosixPath) -> Path:
    """Return where the port of the 1.x test file `original` is, relative to the repository root."""
    return NEXT_TESTS / original.relative_to(TESTS.name)


def is_normalised(path_text: str) -> bool:
    """Return whether `path_text` is a relative path in its shortest form."""
    path = PurePosixPath(path_text)
    return path.as_posix() == path_text and ".." not in path.parts and not path.is_absolute()


def is_original(root: Path, path: PurePosixPath) -> bool:
    """Return whether `path` names an existing 1.x test file."""
    return (
        path.parts[:1] == (TESTS.name,)
        and path.parts[1:2] != (NEXT_TESTS.name,)
        and is_test_file(path)
        and (root / path).is_file()
    )


def dropped_entry_problem(root: Path, node_id: str, reason: object) -> str | None:
    """Return what is wrong with the `[dropped]` entry `node_id = reason`, or None when it is valid."""
    if not isinstance(reason, str) or not reason.strip():
        return "it needs a non-empty reason"
    path_text, separator, node = node_id.partition(NODE_SEPARATOR)
    if not separator or not node or not is_normalised(path_text):
        return "it must be tests/<path>/test_x.py::<test>"
    path = PurePosixPath(path_text)
    if not is_original(root, path):
        return NO_ORIGINAL
    if node not in node_names(root / path):
        return "it names no test of the file"
    port = root / port_of(path)
    if port.is_file() and node in node_names(port):
        return "the test is ported; remove the entry"
    return None


def keep_entry_problem(root: Path, path_text: str, reason: object) -> str | None:
    """Return what is wrong with the `[keep]` entry `path_text = reason`, or None when it is valid."""
    if not isinstance(reason, str) or not reason.strip():
        return "it needs a non-empty reason"
    if not is_normalised(path_text):
        return "it must be tests/<path>/test_x.py"
    path = PurePosixPath(path_text)
    if not is_original(root, path):
        return NO_ORIGINAL
    if (root / port_of(path)).is_file():
        return PORTED
    if path_text in entries(root, REMOVE_TABLE):
        return f"the file is under [{REMOVE_TABLE}] too"
    return None


def remove_entry_problem(root: Path, path_text: str, _reason: object) -> str | None:
    """Return what is wrong with the `[remove]` entry `path_text`, of the rules that concern the ports, or None."""
    path = PurePosixPath(path_text)
    if is_normalised(path_text) and is_original(root, path) and (root / port_of(path)).is_file():
        return PORTED
    return None


def invalid_entries(root: Path) -> list[str]:
    """Describe each invalid entry of the tables."""
    checks = {
        DROPPED_TABLE: dropped_entry_problem,
        REMOVE_TABLE: remove_entry_problem,
        KEEP_TABLE: keep_entry_problem,
    }
    return [
        f"invalid [{table}] entry {key!r}: {problem}"
        for table, entry_problem in checks.items()
        for key, reason in sorted(entries(root, table).items())
        if (problem := entry_problem(root, key, reason)) is not None
    ]


def unported_files(root: Path) -> list[str]:
    """Return each 1.x test file that has no port and needs one."""
    needs_none = {*entries(root, REMOVE_TABLE), *entries(root, KEEP_TABLE), *(path.as_posix() for path in SCAFFOLDING)}
    originals = (
        path.relative_to(root) for path in test_files(root / TESTS) if not path.is_relative_to(root / NEXT_TESTS)
    )
    return [
        original.as_posix()
        for original in originals
        if original.as_posix() not in needs_none and not (root / port_of(PurePosixPath(original))).is_file()
    ]


def missing_nodes(root: Path) -> list[str]:
    """Return the id of each 1.x test node that its mirrored 2.0 file neither ports nor lists as dropped."""
    dropped = entries(root, DROPPED_TABLE)
    missing: list[str] = []
    next_tests = root / NEXT_TESTS
    if not next_tests.is_dir():
        return missing
    for port in test_files(next_tests):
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
    """Report what the 2.0 suite lacks of the 1.x one; exit 1 if there is something."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("--all", action="store_true", help="also report every 1.x test file without a port")
    arguments = parser.parse_args(argv)
    root = Path.cwd()
    if not ((root / "src" / "kwik").is_dir() and (root / TESTS).is_dir()):
        msg = f"check_test_mirror: run from the repository root: {root} has no src/kwik or no tests directory"
        raise SystemExit(msg)
    problems = invalid_entries(root)
    problems += [f"not ported and not listed under [dropped]: {node_id}" for node_id in missing_nodes(root)]
    if arguments.all:
        problems += [f"not ported and not listed under [remove] or [keep]: {path}" for path in unported_files(root)]
    for problem in problems:
        print(problem)
    return INCOMPLETE if problems else 0


if __name__ == "__main__":
    sys.exit(main())
