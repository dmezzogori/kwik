"""
Turn the working tree into the kwik 2.0 tree: the `_next` package and test suite replace the 1.x ones.

Run from the repository root:

    python scripts/swap_next.py --into DIR   # copy the working tree into DIR, then swap the copy
    python scripts/swap_next.py --in-place   # swap the working tree itself

The swap moves every file under `src/kwik/_next/` over `src/kwik/<same path>` and every file under `tests/_next/`
over `tests/<same path>`. Three files under `tests/_next/` are special: `conftest.py` is dropped (it wires the 2.0
suite into the 1.x run), `root_conftest.py` becomes `tests/conftest.py`, and `DROPPED_TESTS.toml` is read, then
dropped: the 1.x test files its `[remove]` table lists are deleted. The swap then deletes its own build scaffolding
and rewrites `kwik._next` to `kwik` and `tests._next` to `tests` in every file under `src/` and `tests/`. Without
`src/kwik/_next/` there is nothing to swap and the tree is left as it is.

Each `[remove]` entry is `"tests/<path>/test_x.py" = "reason"`: a normalised relative path under `tests/`, outside
`tests/_next/`, naming an existing regular file that the 2.0 suite does not provide. Any other entry stops the swap
before it changes anything. `--into` needs a destination that is empty or missing and outside the tree.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from typing import NoReturn

NEXT_SOURCE = Path("src", "kwik", "_next")
NEXT_TESTS = Path("tests", "_next")
DROPPED_CONFTEST = "conftest.py"
ROOT_CONFTEST = "root_conftest.py"
DROPPED_TESTS = "DROPPED_TESTS.toml"
SCAFFOLDING = (
    Path("scripts", "swap_next.py"),
    Path("scripts", "check_test_mirror.py"),
    Path("tests", "test_swap_next.py"),
    Path("tests", "test_check_test_mirror.py"),
)
# Whole dotted names only: `kwik._nextish` and `mytests._next` are left alone.
REWRITES = (
    (re.compile(r"(?<![\w.])kwik\._next(?!\w)"), "kwik"),
    (re.compile(r"(?<![\w.])tests\._next(?!\w)"), "tests"),
)
REWRITTEN_DIRECTORIES = ("src", "tests")
CACHE_DIRECTORY = "__pycache__"
TESTS = "tests"
REMOVE_TABLE = "remove"


def fail(message: str) -> NoReturn:
    """Stop with `message` and a non-zero exit status."""
    text = f"swap_next: {message}"
    raise SystemExit(text)


def check_root(root: Path) -> None:
    """Fail unless `root` is the repository root: `src/kwik` and `tests` exist in it."""
    if not ((root / "src" / "kwik").is_dir() and (root / TESTS).is_dir()):
        fail(f"run from the repository root: {root} has no src/kwik or no tests directory")


def check_destination(root: Path, destination: Path) -> None:
    """Fail unless `destination` is outside `root` and is empty or missing."""
    if destination.is_relative_to(root.resolve()):
        fail(f"the destination {destination} is inside the tree it would copy")
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        fail(f"the destination {destination} must be an empty directory or not exist")


def working_tree_files(root: Path) -> list[Path]:
    """Return the files git lists in `root`, tracked and untracked but not ignored, that exist on disk."""
    git = shutil.which("git")
    if git is None:
        msg = "git is not on PATH"
        raise SystemExit(msg)
    listed = subprocess.run(  # noqa: S603 - git resolved on PATH, fixed arguments
        [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted({Path(name) for name in listed.split("\0") if name and (root / name).is_file()})


def copy_tree(root: Path, destination: Path) -> None:
    """Copy the working tree of `root` into `destination`."""
    for relative in working_tree_files(root):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / relative, target)


def files_under(directory: Path) -> list[Path]:
    """Return the files under `directory`, relative to it, leaving out bytecode caches."""
    return sorted(
        path.relative_to(directory)
        for path in directory.rglob("*")
        if path.is_file() and CACHE_DIRECTORY not in path.relative_to(directory).parts
    )


def move(source: Path, target: Path, root: Path) -> None:
    """Move `source` over `target`, creating its directory, and report the move."""
    target.parent.mkdir(parents=True, exist_ok=True)
    source.replace(target)
    print(f"moved   {source.relative_to(root)} -> {target.relative_to(root)}")


def delete(path: Path, root: Path) -> None:
    """Delete the file or directory `path` if it exists, and report the deletion."""
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()
    else:
        return
    print(f"deleted {path.relative_to(root)}")


def swap_source(root: Path) -> None:
    """Move every file of the `_next` package over its 1.x counterpart and delete the package."""
    next_source = root / NEXT_SOURCE
    for relative in files_under(next_source):
        move(next_source / relative, root / NEXT_SOURCE.parent / relative, root)
    delete(next_source, root)


def suite_targets(next_tests: Path) -> dict[Path, Path]:
    """Map each file the 2.0 suite moves, relative to `tests/_next`, to its place relative to `tests`."""
    targets: dict[Path, Path] = {}
    for relative in files_under(next_tests):
        if relative in {Path(DROPPED_CONFTEST), Path(DROPPED_TESTS)}:
            continue
        targets[relative] = Path(DROPPED_CONFTEST) if relative == Path(ROOT_CONFTEST) else relative
    return targets


def remove_entry_problem(  # noqa: PLR0911 - one return per rule an entry can break
    root: Path, key: str, reason: object, provided: set[PurePosixPath]
) -> str | None:
    """Return what is wrong with the `[remove]` entry `key = reason`, or None when it names a file to delete."""
    if not isinstance(reason, str) or not reason.strip():
        return "it needs a non-empty reason"
    candidate = PurePosixPath(key)
    if "\\" in key or candidate.is_absolute() or candidate.as_posix() != key or ".." in candidate.parts:
        return "it must be a normalised relative path such as tests/<path>/test_x.py"
    if len(candidate.parts) < 2 or candidate.parts[0] != TESTS:  # noqa: PLR2004 - `tests` and a name below it
        return "it must name a file under tests/"
    if candidate.parts[1] == NEXT_TESTS.name:
        return "it must not name a file under tests/_next/"
    path = root / candidate
    if not path.resolve().is_relative_to(root.resolve()):
        return "it resolves outside the tree"
    if path.is_symlink() or not path.is_file():
        return "it must name an existing regular file"
    if candidate in provided:
        return "the 2.0 suite provides that file"
    return None


def removed_files(root: Path) -> list[Path]:
    """Return the 1.x test files `[remove]` lists, failing on any entry that is not a file the swap may delete."""
    next_tests = root / NEXT_TESTS
    dropped_tests = next_tests / DROPPED_TESTS
    if not dropped_tests.is_file():
        return []
    table = tomllib.loads(dropped_tests.read_text("utf-8")).get(REMOVE_TABLE, {})
    if not isinstance(table, dict):
        fail(f"{DROPPED_TESTS}: [{REMOVE_TABLE}] must be a table")
    provided = {PurePosixPath(TESTS, *target.parts) for target in suite_targets(next_tests).values()}
    for key, reason in table.items():
        problem = remove_entry_problem(root, key, reason, provided)
        if problem is not None:
            fail(f"{DROPPED_TESTS} [{REMOVE_TABLE}] entry {key!r}: {problem}")
    return [root / key for key in sorted(table)]


def swap_tests(root: Path, removed: list[Path]) -> None:
    """Move the 2.0 test suite over the 1.x one, install its root conftest and delete the `removed` files."""
    next_tests = root / NEXT_TESTS
    if not next_tests.is_dir():
        return
    for relative, target in suite_targets(next_tests).items():
        move(next_tests / relative, root / TESTS / target, root)
    delete(next_tests, root)
    for path in removed:
        path.unlink()
        print(f"deleted {path.relative_to(root)}")


def rewrite_imports(root: Path) -> None:
    """Rewrite `kwik._next` to `kwik` and `tests._next` to `tests` in the text files under `src/` and `tests/`."""
    for directory in REWRITTEN_DIRECTORIES:
        base = root / directory
        if not base.is_dir():
            continue
        for relative in files_under(base):
            path = base / relative
            try:
                text = path.read_text("utf-8")
            except UnicodeDecodeError:
                continue
            rewritten = text
            for pattern, replacement in REWRITES:
                rewritten = pattern.sub(replacement, rewritten)
            if rewritten != text:
                path.write_text(rewritten, "utf-8")
                print(f"rewrote {path.relative_to(root)}")


def swap(root: Path) -> None:
    """Swap the tree at `root` in place; without `src/kwik/_next/` leave it as it is."""
    if not (root / NEXT_SOURCE).is_dir():
        print(f"{NEXT_SOURCE} does not exist: nothing to swap")
        return
    removed = removed_files(root)
    swap_source(root)
    swap_tests(root, removed)
    for scaffolding in SCAFFOLDING:
        delete(root / scaffolding, root)
    rewrite_imports(root)


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments, copy the tree when asked to, and swap it."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--into", type=Path, metavar="DIR", help="copy the working tree into DIR and swap the copy")
    target.add_argument("--in-place", action="store_true", help="swap the working tree itself")
    arguments = parser.parse_args(argv)
    root = Path.cwd()
    check_root(root)
    if arguments.into is not None:
        destination = arguments.into.resolve()
        check_destination(root, destination)
        copy_tree(root, destination)
        root = destination
    swap(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
