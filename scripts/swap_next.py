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
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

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
REWRITES = (("kwik._next", "kwik"), ("tests._next", "tests"))
REWRITTEN_DIRECTORIES = ("src", "tests")
CACHE_DIRECTORY = "__pycache__"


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


def swap_tests(root: Path) -> None:
    """Move the 2.0 test suite over the 1.x one, install its root conftest and apply `DROPPED_TESTS.toml`."""
    next_tests = root / NEXT_TESTS
    if not next_tests.is_dir():
        return
    removed: dict[str, str] = {}
    dropped_tests = next_tests / DROPPED_TESTS
    if dropped_tests.is_file():
        removed = tomllib.loads(dropped_tests.read_text("utf-8")).get("remove", {})
    for relative in files_under(next_tests):
        source = next_tests / relative
        if relative in {Path(DROPPED_CONFTEST), Path(DROPPED_TESTS)}:
            continue
        target_relative = Path(DROPPED_CONFTEST) if relative == Path(ROOT_CONFTEST) else relative
        move(source, root / NEXT_TESTS.parent / target_relative, root)
    delete(next_tests, root)
    for name in sorted(removed):
        delete(root / name, root)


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
            for old, new in REWRITES:
                rewritten = rewritten.replace(old, new)
            if rewritten != text:
                path.write_text(rewritten, "utf-8")
                print(f"rewrote {path.relative_to(root)}")


def swap(root: Path) -> None:
    """Swap the tree at `root` in place; without `src/kwik/_next/` leave it as it is."""
    if not (root / NEXT_SOURCE).is_dir():
        print(f"{NEXT_SOURCE} does not exist: nothing to swap")
        return
    swap_source(root)
    swap_tests(root)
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
    if arguments.into is not None:
        destination = arguments.into.resolve()
        copy_tree(root, destination)
        root = destination
    swap(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
