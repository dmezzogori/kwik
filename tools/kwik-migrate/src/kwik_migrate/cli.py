"""Command line entry point."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

USAGE_ERROR = 2


def add_root_argument(parser: argparse.ArgumentParser) -> None:
    """Add the ``--root`` option shared by every subcommand."""
    parser.add_argument("--root", type=Path, metavar="DIR", help="project root (default: nearest pyproject.toml)")


def default_root(paths: Sequence[Path]) -> Path:
    """Return the nearest directory at or above the first path holding a ``pyproject.toml``, else that path."""
    first = paths[0].resolve()
    start = first if first.is_dir() else first.parent
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return start


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with the ``prepare`` and ``convert`` groups."""
    parser = argparse.ArgumentParser(prog="kwik-migrate", description="Migrate applications from kwik 1.x to 2.0.")
    groups = parser.add_subparsers(dest="group", required=True, metavar="GROUP")
    prepare = groups.add_parser("prepare", help="analyze a 1.x project before the move")
    prepare.add_subparsers(dest="command", required=True, metavar="COMMAND")
    convert = groups.add_parser("convert", help="rewrite a project to the 2.0 API")
    convert.add_subparsers(dest="command", required=True, metavar="COMMAND")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; usage errors return 2 instead of raising ``SystemExit``."""
    parser = build_parser()
    try:
        parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else USAGE_ERROR
    return 0
