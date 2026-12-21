"""Tests for `scripts/check_coroutines.py`, which keeps the mypy findings that indicate a missed `await`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = ROOT / "scripts" / "check_coroutines.py"
SAMPLE = """
async def f() -> bool: return True
def g() -> int: return 1
async def caller(obj: object) -> None:
    f()
    if not f(): pass
    x = f()
    if x: pass
    if obj: pass
    y: str = g()
"""
EXPECTED_FINDINGS = 3
FAILED = 1


def test_reports_only_coroutine_findings(tmp_path: Path) -> None:
    """Of the four mypy errors in the sample, only the three missed awaits are printed, and the exit status is 1."""
    (tmp_path / "m.py").write_text(SAMPLE)
    result = subprocess.run(  # noqa: S603 - the interpreter and the script path are this checkout's own
        [sys.executable, str(CHECK_SCRIPT), str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == FAILED
    assert len(result.stdout.strip().splitlines()) == EXPECTED_FINDINGS
