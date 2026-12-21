"""
Fail on the mypy findings that indicate a missed `await`.

Run from the repository root:

    python scripts/check_coroutines.py [PATHS...]    # PATHS default to `src tests`

The script runs mypy on PATHS and keeps two kinds of diagnostic: `unused-coroutine` (a coroutine is created and
dropped) and `truthy-bool` when its message names a `Coroutine[...]` type (a coroutine is tested as a boolean, which
is always true). Every other mypy diagnostic is ignored. The kept diagnostics are printed one per line, as mypy
reports them, without mypy's follow-up `note:` lines. The exit status is 1 when any diagnostic is kept, 0 otherwise,
and 2 when mypy itself fails (it crashes, or exits 1 without printing an error) or is missing. mypy runs without a
cache, so the run leaves no files behind.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

DEFAULT_PATHS = ("src", "tests")
UNUSED_COROUTINE = "unused-coroutine"
TRUTHY_BOOL = "truthy-bool"
# The type in the message, so a name that merely contains "Coroutine" does not match.
COROUTINE_TYPE = re.compile(r'(?:has type|returns) "Coroutine\[')
ERROR_MARKER = ": error: "
CODE = re.compile(r"\[(?P<code>[a-z-]+)]$")
MYPY_FINDINGS_STATUS = 1
FAILED = 1
BROKEN = 2


def fail(message: str) -> NoReturn:
    """Stop with `message` and the status that means the check could not run."""
    sys.stderr.write(f"check_coroutines: {message}\n")
    raise SystemExit(BROKEN)


def check_root(root: Path) -> None:
    """Fail unless `root` is the repository root: `src/kwik` and `tests` exist in it."""
    if not ((root / "src" / "kwik").is_dir() and (root / "tests").is_dir()):
        fail(f"run from the repository root: {root} has no src/kwik or no tests directory")


def is_missed_await(line: str) -> bool:
    """Return whether the mypy output `line` is a diagnostic that indicates a missed await."""
    if ERROR_MARKER not in line:
        return False
    found = CODE.search(line.rstrip())
    if found is None:
        return False
    code = found.group("code")
    return code == UNUSED_COROUTINE or (code == TRUTHY_BOOL and COROUTINE_TYPE.search(line) is not None)


def run_mypy(paths: list[str], root: Path) -> subprocess.CompletedProcess[str]:
    """Run mypy on `paths` from `root`, without a cache."""
    if importlib.util.find_spec("mypy") is None:
        fail("mypy is not installed: run `uv sync --all-groups`")
    return subprocess.run(  # noqa: S603 - the interpreter is this environment's own, the arguments are paths
        [sys.executable, "-m", "mypy", "--cache-dir", os.devnull, "--no-error-summary", *paths],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def main(argv: list[str]) -> int:
    """Run the check on `argv` (default `src tests`) and return the exit status."""
    root = Path.cwd()
    check_root(root)
    result = run_mypy(argv or list(DEFAULT_PATHS), root)
    crashed = result.returncode == MYPY_FINDINGS_STATUS and ERROR_MARKER not in result.stdout
    if result.returncode not in {0, MYPY_FINDINGS_STATUS} or crashed:
        fail(f"mypy failed with status {result.returncode}:\n{result.stdout}{result.stderr}")
    findings = [line for line in result.stdout.splitlines() if is_missed_await(line)]
    for line in findings:
        sys.stdout.write(f"{line}\n")
    return FAILED if findings else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
