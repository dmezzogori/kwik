"""
Render the codes of the `convert` command into the README.

The codes are in `src/kwik_migrate/convert/codes.py`. This script rewrites the part of the README between
`<!-- code-table:start -->` and `<!-- code-table:end -->`. With `--check` it rewrites nothing and exits 1 when that part
differs from the codes. It needs the environment of the tool: `uv run python scripts/render_code_table.py`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kwik_migrate.convert.codes import CODES

README = Path(__file__).resolve().parents[1] / "README.md"
START_MARKER = "<!-- code-table:start -->"
END_MARKER = "<!-- code-table:end -->"
COMMAND = "cd tools/kwik-migrate && uv run python scripts/render_code_table.py"


def render() -> str:
    """Return the table, one row for each code."""
    lines = ["| Code | Severity | Family | One entry | Meaning |", "|------|----------|--------|-----------|---------|"]
    lines.extend(
        f"| `{code}` | {spec.severity} | {spec.family} | {spec.unit} | {spec.summary.replace('|', '\\|')} |"
        for code, spec in sorted(CODES.items())
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Rewrite the table in the page, or with `--check` report any difference through the exit status."""
    parser = argparse.ArgumentParser(description="Render the codes of the convert command into the README.")
    parser.add_argument("--check", action="store_true", help="exit 1 when the page differs from the codes")
    parser.add_argument("--page", type=Path, default=README, help="the page to rewrite (default: the README)")
    arguments = parser.parse_args(argv)

    text = arguments.page.read_text(encoding="utf-8")
    before, start, rest = text.partition(START_MARKER)
    _, end, after = rest.partition(END_MARKER)
    if not end:
        parser.error(f"{arguments.page} needs {START_MARKER} followed by {END_MARKER}")
    expected = f"{before}{start}\n\n{render()}\n\n{end}{after}"
    if text == expected:
        return 0
    if arguments.check:
        print(f"{arguments.page} is out of date: run `{COMMAND}`", file=sys.stderr)
        return 1
    arguments.page.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
