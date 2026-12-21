"""Command line entry point."""

from __future__ import annotations

import argparse
import glob
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from kwik_migrate.index import ProjectIndex
from kwik_migrate.prepare import query
from kwik_migrate.prepare.lazy_static import analyse, merge_recorded

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

USAGE_ERROR = 2
FORMATS = ("text", "json")
HOOK_CODE = "QY017"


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
    prepare = groups.add_parser(
        "prepare", help="work on a 1.x project before the move (prepare query rewrites files unless --dry-run)"
    )
    prepare_commands = prepare.add_subparsers(dest="command", required=True, metavar="COMMAND")
    lazy_loads = prepare_commands.add_parser(
        "lazy-loads", help="list lazily loaded relationships and the code reading them (read-only)"
    )
    lazy_loads.add_argument("paths", nargs="+", type=Path, metavar="PATH", help="files or directories to analyse")
    lazy_loads.add_argument("--format", choices=FORMATS, default="text", help="output format (default: text)")
    lazy_loads.add_argument(
        "--recorded", metavar="GLOB", help="merge the lazy loads recorded by the pytest plugin in every matching file"
    )
    add_root_argument(lazy_loads)
    lazy_loads.set_defaults(handler=_run_lazy_loads)
    query_command = prepare_commands.add_parser(
        "query",
        help="rewrite session.query(...) chains to select(...) in place, unless --dry-run",
        description=(
            "Rewrite session.query(...) chains to select(...) statements in place, unless --dry-run, and report the"
            " rest. Run the project's formatter and import sorter afterwards."
        ),
    )
    query_command.add_argument("paths", nargs="+", type=Path, metavar="PATH", help="files or directories to rewrite")
    query_command.add_argument("--dry-run", action="store_true", help="report and show the diff without writing")
    query_command.add_argument("--format", choices=FORMATS, default="text", help="report format (default: text)")
    query_command.add_argument(
        "--diff-out", type=Path, metavar="FILE", help="write the diff to FILE instead of standard error"
    )
    query_command.add_argument(
        "--allow-query-hooks",
        action="store_true",
        help="write the files even when legacy Query hooks (QY017) are found",
    )
    add_root_argument(query_command)
    query_command.set_defaults(handler=_run_query)
    convert = groups.add_parser("convert", help="rewrite a project to the 2.0 API (not yet available)")
    convert.add_subparsers(dest="command", required=True, metavar="COMMAND")
    return parser


class _UsageError(Exception):
    """A user error reported on stderr with exit status 2."""


def _load_recorded(pattern: str) -> list[Any]:
    """Return the records of every file matching ``pattern``, in file name order."""
    files = sorted(p for p in glob.glob(pattern, recursive=True) if Path(p).is_file())  # noqa: PTH207
    if not files:
        msg = f"no recorded file matches {pattern}"
        raise _UsageError(msg)
    records: list[Any] = []
    for name in files:
        try:
            data = json.loads(Path(name).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"cannot read recorded file {name}: {exc}"
            raise _UsageError(msg) from exc
        if not isinstance(data, list):
            msg = f"recorded file {name} does not hold a JSON list"
            raise _UsageError(msg)
        records.extend(data)
    return records


def _check_paths(paths: Sequence[Path]) -> None:
    """Raise a usage error for the first path that does not exist."""
    missing = [p for p in paths if not p.exists()]
    if missing:
        msg = f"no such path: {missing[0]}"
        raise _UsageError(msg)


def _run_lazy_loads(args: argparse.Namespace) -> int:
    _check_paths(args.paths)
    recorded = _load_recorded(args.recorded) if args.recorded is not None else None
    root = args.root if args.root is not None else default_root(args.paths)
    rels, report = analyse(ProjectIndex.build(args.paths, root=root))
    if recorded is not None:
        report.extend(merge_recorded(rels, recorded, root=root).entries)
    print(report.to_json() if args.format == "json" else report.to_text(), end="")
    return 0


def _run_query(args: argparse.Namespace) -> int:
    _check_paths(args.paths)
    root = args.root if args.root is not None else default_root(args.paths)
    diff_out = None
    if args.diff_out is not None:
        try:
            diff_out = args.diff_out.open("w", encoding="utf-8")
        except OSError as exc:
            msg = f"cannot write the diff to {args.diff_out}: {exc.strerror or exc}"
            raise _UsageError(msg) from exc
    try:
        report, diffs = query.run(args.paths, root=root, dry_run=args.dry_run, allow_query_hooks=args.allow_query_hooks)
        diff = "".join(diffs[path] for path in sorted(diffs))
        if diff_out is not None:
            diff_out.write(diff)
        elif diff:
            print(diff, end="", file=sys.stderr)
    finally:
        if diff_out is not None:
            diff_out.close()
    if not args.dry_run and any(e.code == HOOK_CODE and e.severity == "edit" for e in report.entries):
        print(
            "kwik-migrate: no file written: legacy Query hooks (QY017) would no longer run for translated queries;"
            " move them, or pass --allow-query-hooks to write anyway",
            file=sys.stderr,
        )
    print(report.to_json() if args.format == "json" else report.to_text(), end="")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; usage errors return 2 instead of raising ``SystemExit``."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else USAGE_ERROR
    try:
        return args.handler(args)
    except _UsageError as exc:
        print(f"kwik-migrate: {exc}", file=sys.stderr)
        return USAGE_ERROR
