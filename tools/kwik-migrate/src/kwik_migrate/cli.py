"""Command line entry point."""

from __future__ import annotations

import argparse
import glob
import io
import json
import sys
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from kwik_migrate.convert.config import LIST_KEYS, STRING_KEYS, Config
from kwik_migrate.convert.run import convert_project
from kwik_migrate.diffs import diff_bytes
from kwik_migrate.index import ProjectIndex, counted
from kwik_migrate.interrupts import hides_interrupt, signals_held
from kwik_migrate.prepare import query
from kwik_migrate.prepare.lazy_static import analyse, merge_recorded
from kwik_migrate.writing import WriteError

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from typing import IO, Any, BinaryIO

    from kwik_migrate.report import Report
    from kwik_migrate.writing import Rewrites

USAGE_ERROR = 2
INTERRUPTED = 130  # as for a program that Ctrl-C ends
FORMATS = ("text", "json")
HOOK_CODE = "QY017"
PROJECT_FILE = "pyproject.toml"
NOTHING_CHANGED = "no file was changed"
HOOKS_FOUND = (
    "kwik-migrate: no file written: legacy Query hooks (QY017) would no longer run for translated queries;"
    " move them, or pass --allow-query-hooks to write anyway"
)
LEFT_OUT = "kwik-migrate: Python files that were left out"
OUTSIDE = "kwik-migrate: files outside the project that {} rewritten, where a link leads"
AFTER_CONVERT = (
    "kwik-migrate: run the import sorter and the formatter of the project on the converted files: the new imports are"
    " not sorted, and lines can be too long"
)


def add_root_argument(parser: argparse.ArgumentParser) -> None:
    """Add the ``--root`` option shared by every subcommand."""
    parser.add_argument("--root", type=Path, metavar="DIR", help="project root (default: nearest pyproject.toml)")


def add_output_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the options shared by the subcommands that rewrite files."""
    parser.add_argument("--dry-run", action="store_true", help="report and show the diff without writing")
    parser.add_argument("--format", choices=FORMATS, default="text", help="report format (default: text)")
    parser.add_argument(
        "--diff-out", type=Path, metavar="FILE", help="write the diff to FILE instead of standard error"
    )


def default_root(paths: Sequence[Path]) -> Path:
    """Return the nearest directory at or above the first path holding a ``pyproject.toml``, else that path."""
    first = paths[0].resolve()
    start = first if first.is_dir() else first.parent
    for candidate in (start, *start.parents):
        if (candidate / PROJECT_FILE).is_file():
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
    add_output_arguments(query_command)
    query_command.add_argument(
        "--allow-query-hooks",
        action="store_true",
        help="write the files even when legacy Query hooks (QY017) are found",
    )
    add_root_argument(query_command)
    query_command.set_defaults(handler=_run_query)
    _add_convert(groups)
    return parser


def _add_convert(groups: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``convert`` command; the settings of its options have the names of the configuration."""
    convert = groups.add_parser(
        "convert",
        usage="%(prog)s ROOT [options]",  # an option that takes several values would take ROOT too
        help="rewrite a project to the 2.0 API in place, unless --dry-run",
        description=(
            "Rewrite a project to the asynchronous API of kwik 2.0 in place, unless --dry-run, and report what is left"
            " to do by hand. Commit first, and run the project's import sorter and formatter afterwards. The settings"
            " are those of [tool.kwik-migrate] in the project's pyproject.toml: a list given here extends the one"
            " there, a single value replaces it."
        ),
    )
    convert.add_argument("root", type=Path, metavar="ROOT", help="directory of the project, with its pyproject.toml")
    add_output_arguments(convert)
    for option, setting, metavar, text in (
        ("--keep-sync", "keep_sync", "X", "module or module:function that stays synchronous"),
        ("--async-root", "async_roots", "X", "module or module:function that the event loop runs"),
        ("--store", "stores", "X", "class that holds a session, by its dotted name"),
        ("--manifest-overlay", "manifest_overlays", "PATH", "TOML file with [[symbol]] rows that extend the API table"),
    ):
        convert.add_argument(
            option, dest=setting, nargs="+", action="extend", metavar=metavar, help=f"{text}; repeatable"
        )
    convert.add_argument("--runner", metavar="MOD:ATTR", help="the AsyncRunner that runs the bodies of Celery tasks")
    convert.add_argument(
        "--tests-path", metavar="DIR", help="directory of the tests, relative to ROOT (default: tests)"
    )
    convert.set_defaults(handler=_run_convert)


class _UsageError(Exception):
    """A user error reported on stderr with exit status 2."""


class _OutputError(_UsageError):
    """The report or the diff could not be written."""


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


def _check_project(root: Path) -> None:
    """Raise a usage error when ``root`` is not the directory of a project, with its ``pyproject.toml``."""
    if not root.is_dir():
        msg = f"no such directory: {root}"
        raise _UsageError(msg)
    if not (root / PROJECT_FILE).is_file():
        nearest = default_root([root])
        is_there = (nearest / PROJECT_FILE).is_file()
        rest = f"; the nearest one above it is in {nearest}" if is_there else ", nor above it; an empty one is enough"
        msg = f"no {PROJECT_FILE} in {root}{rest}"
        raise _UsageError(msg)


@contextmanager
def _diff_output(path: Path | None, root: Path) -> Iterator[BinaryIO | None]:
    """
    Give the file for the diffs, or standard error without a ``path``.

    The file is opened before the work begins, to see that it can be, and keeps its text until there is a new one. A
    Python file of the project at ``root`` is refused.
    """
    if path is None:
        yield sys.stderr and sys.stderr.buffer
        return
    target = path.resolve()
    if target.suffix == ".py" and target.is_relative_to(root.resolve()):
        msg = f"the diff cannot go to a Python file of the project: {path}"
        raise _UsageError(msg)
    try:
        file = path.open("ab")
    except OSError as exc:
        msg = f"cannot write the diff to {path}: {exc.strerror or exc}"
        raise _UsageError(msg) from exc
    with file:
        yield file


def _write_out[Text: (str, bytes)](stream: IO[Text] | None, text: Text, what: str, *, replaces: bool = False) -> None:
    """Write ``text``, in the place of what a file has if it ``replaces`` that; what the shell has closed is None."""
    if stream is None:
        msg = f"cannot write {what}: the stream is closed"
        raise _OutputError(msg)
    try:
        if replaces:
            stream.truncate(0)
        stream.write(text)
        stream.flush()
    except OSError as exc:
        with suppress(OSError):  # it would fail once more when Python ends, and change the exit status
            stream.close()
        reason = "the reader closed the pipe" if isinstance(exc, BrokenPipeError) else exc.strerror or exc
        msg = f"cannot write {what}: {reason}"
        raise _OutputError(msg) from exc


def _put_out(args: argparse.Namespace, report: Report, diffs: Mapping[Path, str], output: BinaryIO | None) -> None:
    """Write the diffs, in the order of their files, to ``output``, and then the report: no file has changed yet."""
    what = "the diff" if args.diff_out is None else f"the diff to {args.diff_out}"
    is_file = args.diff_out is not None and args.diff_out.is_file()  # and no pipe or terminal
    try:
        _write_out(output, diff_bytes("".join(diffs[path] for path in sorted(diffs))), what, replaces=is_file)
        _write_out(sys.stdout, report.to_json() if args.format == "json" else report.to_text(), "the report")
    except _OutputError as exc:
        msg = f"{exc}; {NOTHING_CHANGED}"
        raise _UsageError(msg) from exc


def _tell(*messages: str) -> None:
    """Print lines on standard error, if there is one: for ``print``, None is standard output."""
    if sys.stderr is not None and not sys.stderr.closed:
        for message in messages:
            print(message, file=sys.stderr)


def _tell_interrupted(args: argparse.Namespace) -> None:
    """Say what an interrupt left: ``_write_files`` notes in ``args`` that the files are written."""
    is_written = getattr(args, "is_written", False)
    _tell(f"kwik-migrate: interrupted; {'all files were written' if is_written else NOTHING_CHANGED}")


def _write_files(args: argparse.Namespace, files: Rewrites, *messages: str) -> int:
    """
    Write the files of a command, all or none, then print the messages, and return the exit status.

    Ctrl-C waits until both are done: a traceback, or no summary, would look as if nothing had been written.
    """
    status = 0
    try:
        with signals_held():
            try:
                files.write()
            except WriteError as exc:
                status = USAGE_ERROR
                _tell(f"kwik-migrate: {exc}")
            else:
                args.is_written = bool(files.converted)
                _tell(*messages)
    except KeyboardInterrupt:
        if status == 0:
            _tell_interrupted(args)
        return INTERRUPTED
    return status


def _about_links(args: argparse.Namespace, root: Path, left_out: Sequence[str], changed: Iterable[Path]) -> list[str]:
    """Say what is not read, and which of the files that change are outside the project: only a link leads there."""
    outside = sorted(str(path.resolve()) for path in changed if not path.resolve().is_relative_to(root.resolve()))
    verb = "would be" if getattr(args, "dry_run", False) else "are"
    return [
        *([f"{LEFT_OUT}: {', '.join(left_out)}"] if left_out else []),
        *([f"{OUTSIDE.format(verb)}: {', '.join(outside)}"] if outside else []),
    ]


def _run_lazy_loads(args: argparse.Namespace) -> int:
    _check_paths(args.paths)
    recorded = _load_recorded(args.recorded) if args.recorded is not None else None
    root = args.root if args.root is not None else default_root(args.paths)
    index = ProjectIndex.build(args.paths, root=root)
    rels, report = analyse(index)
    if recorded is not None:
        report.extend(merge_recorded(rels, recorded, root=root).entries)
    print(report.to_json() if args.format == "json" else report.to_text(), end="")
    _tell(*_about_links(args, root, index.left_out(), ()))
    return 0


def _run_query(args: argparse.Namespace) -> int:
    _check_paths(args.paths)
    root = args.root if args.root is not None else default_root(args.paths)
    excluded: dict[Path, str] = {}
    with _diff_output(args.diff_out, root) as output:
        report, diffs, files = query.run(
            args.paths, root=root, allow_query_hooks=args.allow_query_hooks, excluded=excluded
        )
        _put_out(args, report, diffs, output)
    is_held = any(e.code == HOOK_CODE and e.severity == "edit" for e in report.entries)
    linked = (path for path in (diffs if args.dry_run else files.converted) if path != path.resolve())
    messages = _about_links(args, root, counted(excluded), linked)
    if args.dry_run:
        _tell(*messages)
        return 0
    return _write_files(args, files, *messages, *([HOOKS_FOUND] if is_held else []))


def _run_convert(args: argparse.Namespace) -> int:
    """
    Convert a project, and write its files last.

    A second run lists fewer entries than the first, so the report has to be out before the files change.
    """
    _check_project(args.root)
    try:
        config = Config.load(args.root, {key: getattr(args, key, None) for key in (*STRING_KEYS, *LIST_KEYS)})
    except ValueError as exc:
        raise _UsageError(str(exc)) from exc
    tests = args.root / config.tests_path
    if config.tests_path != Config.tests_path and not tests.is_dir():  # a project may have no tests
        msg = f"tests_path: no such directory: {tests}"
        raise _UsageError(msg)
    with _diff_output(args.diff_out, args.root) as output:
        conversion = convert_project(args.root, config)
        _put_out(args, conversion.report, conversion.diffs, output)
    messages = [*(f"kwik-migrate: {name}" for name in conversion.unmatched), conversion.report.summary()]
    messages += _about_links(args, args.root, conversion.left_out, conversion.diffs)
    if conversion.diffs:
        messages.append(AFTER_CONVERT)
    messages += [
        f"kwik-migrate: {path} was not converted: see its PARSE entry" for path in conversion.report.not_converted()
    ]
    if conversion.report.failed_reports():
        messages.append("kwik-migrate: the report is not complete: see its REPORT entry")
    if args.dry_run:
        _tell(*messages)
        return 0
    return _write_files(args, conversion.files, *messages)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; usage errors return 2 instead of raising ``SystemExit``."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")  # as standard error, for a terminal that lacks a character
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else USAGE_ERROR
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # of the code that is read: Python has told its authors
            return args.handler(args)
    except _UsageError as exc:
        _tell(f"kwik-migrate: {exc}")
        return USAGE_ERROR
    except (KeyboardInterrupt, Exception) as exc:
        if not hides_interrupt(exc):
            raise
        _tell_interrupted(args)
        return INTERRUPTED
