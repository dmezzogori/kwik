"""Tests for `scripts/check_coroutines.py`, which keeps the mypy findings that indicate a missed `await`."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = ROOT / "scripts" / "check_coroutines.py"
SAMPLE = """
async def f() -> bool: return True
def g() -> int: return 1
class Plain: ...
class CoroutineRunner: ...
async def caller(obj: object) -> None:
    f()
    if not f(): pass
    x = f()
    if x: pass
    if obj: pass
    y: str = g()
def plain(p: Plain) -> None:
    if p: pass
def runner(r: CoroutineRunner) -> None:
    if r: pass
"""
CLEAN_SAMPLE = """
async def f() -> bool: return True
async def caller() -> bool:
    return await f()
"""
EXPECTED_FINDINGS = 3
CLEAN = 0
FAILED = 1
BROKEN = 2
CRASHING_MYPY = "raise RuntimeError('mypy is broken')\n"


def run_check(*paths: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the check on `paths` from the repository root, with `env` as the environment when given."""
    return subprocess.run(  # noqa: S603 - the interpreter and the script path are this checkout's own
        [sys.executable, str(CHECK_SCRIPT), *paths],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_reports_only_coroutine_findings(tmp_path: Path) -> None:
    """Of the mypy errors in the sample, only the three missed awaits are printed, and the exit status is 1."""
    (tmp_path / "m.py").write_text(SAMPLE)
    result = run_check(str(tmp_path))
    assert result.returncode == FAILED
    assert len(result.stdout.strip().splitlines()) == EXPECTED_FINDINGS


def test_clean_sample_exits_zero(tmp_path: Path) -> None:
    """Code that awaits its coroutines prints nothing and exits 0."""
    (tmp_path / "m.py").write_text(CLEAN_SAMPLE)
    result = run_check(str(tmp_path))
    assert result.returncode == CLEAN
    assert result.stdout == ""


def test_bad_path_exits_two(tmp_path: Path) -> None:
    """A path mypy cannot read is a failure of the check, not a clean run."""
    result = run_check(str(tmp_path / "missing"))
    assert result.returncode == BROKEN
    assert "mypy failed" in result.stderr


def test_crashing_mypy_exits_two(tmp_path: Path) -> None:
    """A mypy that dies with an exception (status 1, no diagnostics) is reported as a failure, not as clean."""
    stub = tmp_path / "stub"
    (stub / "mypy").mkdir(parents=True)
    (stub / "mypy" / "__init__.py").write_text("")
    (stub / "mypy" / "__main__.py").write_text(CRASHING_MYPY)
    (tmp_path / "m.py").write_text(CLEAN_SAMPLE)
    environment = {**os.environ, "PYTHONPATH": str(stub)}
    result = run_check(str(tmp_path / "m.py"), env=environment)
    assert result.returncode == BROKEN
    assert "mypy is broken" in result.stderr
