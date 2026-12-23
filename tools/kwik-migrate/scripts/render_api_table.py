"""
Render the kwik 2.0 API table into the handbook page `docs/handbook/docs/migration-2.0.md`.

The table is `src/kwik_migrate/data/kwik_2_0.toml`. The page keeps its own prose; this script rewrites the section
between `<!-- api-table:start -->` and `<!-- api-table:end -->`. With `--check` it rewrites nothing and exits 1 when the
section differs from what the table renders to. Standard library only.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any

TOOL_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = TOOL_ROOT.parents[1]
TABLE_PATH = TOOL_ROOT / "src" / "kwik_migrate" / "data" / "kwik_2_0.toml"
HANDBOOK_PAGE = REPOSITORY_ROOT / "docs" / "handbook" / "docs" / "migration-2.0.md"

START_MARKER = "<!-- api-table:start -->"
END_MARKER = "<!-- api-table:end -->"


def load_table(path: Path = TABLE_PATH) -> dict[str, Any]:
    """Read the API table."""
    with path.open("rb") as handle:
        return tomllib.load(handle)


def cell(text: str) -> str:
    """Escape text for a Markdown table cell."""
    return text.replace("|", "\\|").replace("\n", " ")


def code_list(items: list[str]) -> str:
    """Return the items as inline code, comma separated."""
    return ", ".join(f"`{item}`" for item in items)


def symbol_notes(symbol: dict[str, Any]) -> str:
    """Return the Notes cell of a symbol row: the note, then what else the row states."""
    parts = []
    if symbol["note"]:
        parts.append(symbol["note"].rstrip(".") + ".")
    if symbol["replacement"]:
        parts.append(f"Replaced by `{symbol['replacement']}`.")
    if symbol["added_params"]:
        parts.append(f"New parameters, passed by keyword: {code_list(symbol['added_params'])}.")
    if symbol["instance_of"]:
        parts.append(f"Instance of `{symbol['instance_of']}`.")
    if symbol["bases"]:
        parts.append(f"Bases: {code_list(symbol['bases'])}.")
    if symbol["context_manager"]:
        parts.append("Used with `async with`.")
    if symbol["blocking"]:
        parts.append("Blocks the calling thread.")
    if symbol["aliases"]:
        parts.append(f"Also importable as {code_list(symbol['aliases'])}.")
    return cell(" ".join(parts))


def render_symbols(table: dict[str, Any]) -> list[str]:
    """Render the symbol rows."""
    lines = ["### Names", "", "| Name | Kind | 2.0 | Notes |", "|---|---|---|---|"]
    lines.extend(
        f"| `{cell(symbol['name'])}` | {symbol['kind']} | {symbol['fate']} | {symbol_notes(symbol)} |"
        for symbol in sorted(table["symbol"], key=lambda row: row["name"])
    )
    return lines


def render_protocols(table: dict[str, Any]) -> list[str]:
    """Render the protocol rows."""
    lines = ["### Protocols", "", "| Protocol | Methods that become coroutines |", "|---|---|"]
    lines.extend(
        f"| `{protocol['name']}` | {code_list(protocol['methods'])} |"
        for protocol in sorted(table["protocol"], key=lambda row: row["name"])
    )
    return lines


def fixture_notes(fixture: dict[str, Any]) -> str:
    """Return the note of a fixture row, with what 2.0 loads with the object that a factory gives."""
    note = cell(fixture["note"])
    if "loads" not in fixture:
        return note
    loaded = code_list(fixture["loads"])
    return f"{note}. Relationships loaded with the object: {loaded}" if loaded else f"{note}. No relationship is loaded"


def render_fixtures(table: dict[str, Any]) -> list[str]:
    """Render the fixture rows."""
    lines = ["### Fixtures", "", "| Fixture | Scope | Async | Value | 2.0 | Notes |", "|---|---|---|---|---|---|"]
    lines.extend(
        f"| `{fixture['name']}` | {fixture['scope']} | {'yes' if fixture['async'] else 'no'} | "
        f"`{cell(fixture['type'])}` | {fixture['fate']} | {fixture_notes(fixture)} |"
        for fixture in sorted(table["fixture"], key=lambda row: row["name"])
    )
    return lines


def awaited(row: dict[str, Any]) -> str:
    """Return the Awaited cell of a method of an async class."""
    if row["awaitable"] and row["context_manager"]:
        return "unless entered with `async with`"
    return "yes" if row["awaitable"] else "no"


def render_session_methods(table: dict[str, Any]) -> list[str]:
    """Render the rows for the methods of SQLAlchemy's async classes."""
    lines = [
        "### Methods of `AsyncSession`, `AsyncEngine` and `AsyncConnection`",
        "",
        "| Class | Method | Awaited | Used with `async with` |",
        "|---|---|---|---|",
    ]
    rows = sorted(table["asyncsession"], key=lambda row: (row["owner"], row["method"]))
    lines.extend(
        f"| `{row['owner']}` | `{row['method']}` | {awaited(row)} | {'yes' if row['context_manager'] else 'no'} |"
        for row in rows
    )
    return lines


def render(table: dict[str, Any]) -> str:
    """Return the generated section of the handbook page, without the markers."""
    sections = [render_symbols(table), render_protocols(table), render_fixtures(table), render_session_methods(table)]
    return "\n\n".join("\n".join(section) for section in sections)


def split_page(text: str) -> tuple[str, str, str]:
    """Split a page into the text before the section, the section, and the text after it."""
    start = text.find(START_MARKER)
    end = text.find(END_MARKER)
    if start < 0 or end < start:
        msg = f"the page needs {START_MARKER} followed by {END_MARKER}"
        raise ValueError(msg)
    after_start = start + len(START_MARKER)
    return text[:after_start], text[after_start:end], text[end:]


def extract(page: Path) -> str:
    """Return the generated section of the page, without the markers."""
    _, section, _ = split_page(page.read_text(encoding="utf-8"))
    return section.strip("\n")


def main(argv: list[str] | None = None) -> int:
    """Rewrite the section of the handbook page, or with `--check` report any difference through the exit status."""
    parser = argparse.ArgumentParser(description="Render the kwik 2.0 API table into the handbook page.")
    parser.add_argument("--check", action="store_true", help="exit 1 when the page differs from the table")
    parser.add_argument("--table", type=Path, default=TABLE_PATH, help="the API table (default: the packaged one)")
    parser.add_argument("--page", type=Path, default=HANDBOOK_PAGE, help="the handbook page to rewrite")
    arguments = parser.parse_args(argv)

    rendered = render(load_table(arguments.table))
    text = arguments.page.read_text(encoding="utf-8")
    before, _, after = split_page(text)
    expected = f"{before}\n\n{rendered}\n\n{after}"
    if text == expected:
        return 0
    if arguments.check:
        print(f"{arguments.page} is out of date: run tools/kwik-migrate/scripts/render_api_table.py", file=sys.stderr)
        return 1
    arguments.page.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
