"""Command line entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from kwik_migrate.index import ProjectIndex
from kwik_migrate.prepare.lazy_static import analyse

if TYPE_CHECKING:
    from collections.abc import Sequence

USAGE_ERROR = 2
FORMATS = ("text", "json")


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
    prepare_commands = prepare.add_subparsers(dest="command", required=True, metavar="COMMAND")
    lazy_loads = prepare_commands.add_parser(
        "lazy-loads", help="list lazily loaded relationships and the code reading them"
    )
    lazy_loads.add_argument("paths", nargs="+", type=Path, metavar="PATH", help="files or directories to analyse")
    lazy_loads.add_argument("--format", choices=FORMATS, default="text", help="output format (default: text)")
    add_root_argument(lazy_loads)
    lazy_loads.set_defaults(handler=_run_lazy_loads)
    convert = groups.add_parser("convert", help="rewrite a project to the 2.0 API")
    convert.add_subparsers(dest="command", required=True, metavar="COMMAND")
    return parser


def _run_lazy_loads(args: argparse.Namespace) -> int:
    missing = [p for p in args.paths if not p.exists()]
    if missing:
        print(f"kwik-migrate: no such path: {missing[0]}", file=sys.stderr)
        return USAGE_ERROR
    root = args.root if args.root is not None else default_root(args.paths)
    _, report = analyse(ProjectIndex.build(args.paths, root=root))
    print(report.to_json() if args.format == "json" else report.to_text(), end="")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; usage errors return 2 instead of raising ``SystemExit``."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else USAGE_ERROR
    return args.handler(args)
