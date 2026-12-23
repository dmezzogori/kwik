"""Tests for the ``convert`` command: its options, what it writes, and what it prints."""

import io
import json
import os
import re
import shutil
import signal
import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
from kwik_migrate import cli, writing
from kwik_migrate.convert import pipeline
from kwik_migrate.convert import run as convert_run
from kwik_migrate.convert.codes import CODES, entry
from kwik_migrate.convert.config import LIST_KEYS, STRING_KEYS, Config
from kwik_migrate.convert.pipeline import ConvertResult
from kwik_migrate.convert.run import Conversion, ConvertReport, convert_project
from kwik_migrate.convert.transform import FileStats
from kwik_migrate.report import Entry
from kwik_migrate.writing import Rewrites

from tests.conftest import FULL, apply_diff, command, write

from .conftest import FIXTURES, symbol_row, write_files

type Copy = Callable[[str], Path]

USAGE_ERROR = 2
INTERRUPTED = 130
PROJECTS = sorted(path.name for path in FIXTURES.iterdir())
UNCHANGED = {"lazy_project"}
"""The fixture projects without anything to convert."""
ASYNC = '[tool.kwik-migrate]\nasync_roots = ["app"]\n'
ASYNC_M = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'
USERS = "from kwik.crud import crud_users\n"
LOAD = "def load(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\n"
LOADED = "async def load(ctx):\n    return await crud_users.get(entity_id=1, context=ctx)\n"


def tree(root: Path) -> dict[str, tuple[int, bytes | None]]:
    """Return every file and directory below ``root``, with the time of its last change and its bytes."""
    return {
        path.relative_to(root).as_posix(): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


def several_modules(tmp_path: Path, *names: str) -> list[Path]:
    """Write a project whose modules, all of them async, have the same source, and return their paths."""
    write_files(tmp_path, {"pyproject.toml": ASYNC} | {f"src/app/{name}.py": USERS + LOAD for name in names})
    return [tmp_path / f"src/app/{name}.py" for name in names]


def one_module(tmp_path: Path, source: str = USERS + LOAD) -> Path:
    """Write a project whose module ``app.m`` is async and return the path of the module."""
    write_files(tmp_path, {"pyproject.toml": ASYNC_M, "src/app/m.py": source})
    return tmp_path / "src/app/m.py"


# -- what is written -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", PROJECTS)
def test_dry_run_writes_nothing_and_a_second_run_changes_nothing(
    copy_of: Copy, tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run prints what the real one does and leaves every file alone, as a second run does, without a diff."""
    root, diff = copy_of(name), tmp_path / "convert.diff"
    args = ["convert", str(root), "--format", "json", "--diff-out", str(diff)]
    before = tree(root)
    assert cli.main([*args, "--dry-run"]) == 0
    dry, dry_diff = capsys.readouterr(), diff.read_bytes()
    assert tree(root) == before

    assert cli.main(args) == 0
    assert (capsys.readouterr(), diff.read_bytes()) == (dry, dry_diff)
    after = tree(root)
    changed = {path for path, state in after.items() if state != before.get(path)}
    assert after.keys() == before.keys()
    assert changed == {line.removeprefix("+++ b/") for line in dry_diff.decode().splitlines() if line[:4] == "+++ "}
    assert bool(changed) == (name not in UNCHANGED)

    assert cli.main(args) == 0
    assert tree(root) == after
    assert diff.read_bytes() == b""
    assert "functions_converted=0 awaits_inserted_src=0 " in capsys.readouterr().err


def test_the_encoding_the_line_ends_and_the_byte_order_mark_are_kept(tmp_path: Path) -> None:
    """The files are written as bytes, and the diff is one of bytes: git makes the same files with it."""
    root, original = tmp_path / "project", tmp_path / "original"
    sources = {
        "marked.py": b"\xef\xbb\xbf" + (USERS + LOAD).replace("\n", "\r\n").encode(),
        "latin.py": b"# -*- coding: latin-1 -*-\nNAME = '\xe8'\n" + (USERS + LOAD).encode(),
        "open.py": (USERS + LOAD).rstrip("\n").encode(),
    }
    for path in several_modules(root, *(name.removesuffix(".py") for name in sources)):
        path.write_bytes(sources[path.name])
    shutil.copytree(root, original)
    assert cli.main(["convert", str(root), "--diff-out", str(tmp_path / "convert.diff")]) == 0
    written = {name: (root / "src/app" / name).read_bytes() for name in sources}
    assert written == {
        "marked.py": b"\xef\xbb\xbf" + (USERS + LOADED).replace("\n", "\r\n").encode(),
        "latin.py": sources["latin.py"].replace(LOAD.encode(), LOADED.encode()),
        "open.py": (USERS + LOADED).rstrip("\n").encode(),
    }
    apply_diff(tmp_path / "convert.diff", original)
    assert {name: (original / "src/app" / name).read_bytes() for name in sources} == written


def test_a_file_that_cannot_be_parsed_is_reported_and_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other files are converted; its entry has no family."""
    path = one_module(tmp_path)
    broken = write(tmp_path / "src/app/broken.py", "def f(:\n")
    assert cli.main(["convert", str(tmp_path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["PARSE"] == 1
    assert payload["counts_by_family"]["none"] == {"edit": 1}
    assert broken.read_text() == "def f(:\n"
    assert path.read_text() == USERS + LOADED


def test_an_error_before_the_end_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every result and every diff is there before the first file is written."""
    several_modules(tmp_path, "m", "other")
    before, made = tree(tmp_path), []

    def fails_later(_before: bytes, _after: bytes, name: str) -> str:
        made.append(name)
        if len(made) > 1:
            msg = "no diff"
            raise RuntimeError(msg)
        return ""

    monkeypatch.setattr(convert_run, "unified_diff", fails_later)
    with pytest.raises(RuntimeError, match="no diff"):
        cli.main(["convert", str(tmp_path)])
    assert tree(tmp_path) == before


def test_a_file_that_cannot_be_written_leaves_the_project_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What was written before it gets its bytes back, and the command says which file it was."""
    path, other = several_modules(tmp_path, "m", "other")
    write_bytes, written = Path.write_bytes, []

    def refuses(self: Path, data: bytes) -> int:
        if self.name == "other.py":
            raise PermissionError(13, "Permission denied", str(self))
        written.append((self.name, data))
        return write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", refuses)
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff")]) == USAGE_ERROR
    message = f"kwik-migrate: cannot write {other}: Permission denied; no file was changed\n"
    assert capsys.readouterr().err == message
    assert written == [("m.py", (USERS + LOADED).encode()), ("m.py", (USERS + LOAD).encode())]
    assert path.read_text() == other.read_text() == USERS + LOAD


def test_the_restore_tries_every_file_and_names_those_that_are_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each with its state: the disk is full at the third file, and the second one refuses its old bytes."""
    first, second, third, last = several_modules(tmp_path, "a", "b", "c", "d")
    write_bytes, new = Path.write_bytes, (USERS + LOADED).encode()

    def refuses(self: Path, data: bytes) -> int:
        if self == third:
            write_bytes(self, b"")
            raise OSError(28, "No space left on device")
        if self == second and data != new:
            raise PermissionError(13, "Permission denied", str(self))
        return write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", refuses)
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff")]) == USAGE_ERROR
    assert capsys.readouterr().err == (
        f"kwik-migrate: cannot write {third}: No space left on device; not restored: {second} (converted),"
        f" {third} (damaged)\n"
    )
    assert [path.read_text() for path in (first, second, third, last)] == [
        USERS + LOAD,
        USERS + LOADED,
        "",
        USERS + LOAD,
    ]


NEEDS_SIGNALS = pytest.mark.skipif(not hasattr(signal, "pthread_sigmask"), reason="signals cannot be held back here")


def signal_at_each_file(name: str, *, refused: str = "") -> str:
    """Return the statements that send a signal before each file is written, and refuse to write one of them."""
    default = f"signal.signal(signal.{name}, signal.SIG_DFL)\n"  # one that this process ignores is ignored there too
    return (
        "import os, pathlib, resource, signal\nwrite_bytes = pathlib.Path.write_bytes\n"
        f"resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n{'' if name == 'SIGINT' else default}"
        "def write(self, data):\n"
        f"    os.kill(os.getpid(), signal.{name})\n"
        f"    if self.name == {refused!r}:\n        raise PermissionError(13, 'Permission denied')\n"
        "    return write_bytes(self, data)\n"
        "pathlib.Path.write_bytes = write"
    )


@NEEDS_SIGNALS
@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"])
def test_a_signal_waits_until_all_files_are_written(tmp_path: Path, name: str) -> None:
    """One that comes with every file ends the command, but only after the last file and the summary."""
    status = INTERRUPTED if name == "SIGINT" else -signal.Signals[name]
    paths = several_modules(tmp_path, "a", "b", "c")
    diff = str(tmp_path / "convert.diff")
    done = command("convert", str(tmp_path), "--diff-out", diff, first=signal_at_each_file(name))
    assert done.returncode == status
    assert {path.read_text() for path in paths} == {USERS + LOADED}
    summary, after, *last = done.stderr.splitlines()
    assert summary.startswith("functions_converted=3 ")
    assert "import sorter" in after
    assert last == (["kwik-migrate: interrupted; all files were written"] if name == "SIGINT" else [])


@NEEDS_SIGNALS
def test_an_interrupt_does_not_hide_that_a_file_could_not_be_written(tmp_path: Path) -> None:
    """The message says how the project was left, and not that all files were written."""
    paths = several_modules(tmp_path, "a", "b", "c")
    first, diff = signal_at_each_file("SIGINT", refused="b.py"), str(tmp_path / "convert.diff")
    done = command("convert", str(tmp_path), "--diff-out", diff, first=first)
    assert done.returncode == INTERRUPTED
    assert {path.read_text() for path in paths} == {USERS + LOAD}
    assert done.stderr == f"kwik-migrate: cannot write {paths[1]}: Permission denied; no file was changed\n"


@NEEDS_SIGNALS
def test_an_interrupt_with_nothing_to_write_does_not_speak_of_files(tmp_path: Path) -> None:
    """A second run changes no file."""
    one_module(tmp_path, USERS + LOADED)
    first = (
        "import os, signal\nfrom kwik_migrate.writing import Rewrites\n"
        "Rewrites.write = lambda self: os.kill(os.getpid(), signal.SIGINT)"
    )
    done = command("convert", str(tmp_path), first=first)
    assert done.returncode == INTERRUPTED
    assert done.stderr.splitlines()[-1] == "kwik-migrate: interrupted; no file was changed"


@pytest.mark.parametrize(
    ("moment", "is_written"),
    [
        ((signal, "pthread_sigmask"), False),  # before the signals are held
        ((writing, "_read"), False),  # while the files are compared with what was read
        ((cli, "_tell"), True),  # while the summary is printed
        ((cli, "_write_files"), True),  # when all is done
    ],
)
def test_an_interrupt_near_the_writing_says_whether_the_files_are_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    moment: tuple[object, str],
    *,
    is_written: bool,
) -> None:
    """It can come just before the first file and just after the last, and, where signals cannot be held, between."""
    paths, function = several_modules(tmp_path, "a", "b"), getattr(*moment, None)

    def interrupted(*args: object) -> None:
        monkeypatch.setattr(*moment, function, raising=False)
        if moment[1] == "_write_files":
            cli._write_files(*args)
        raise KeyboardInterrupt

    if moment[0] is not signal:
        monkeypatch.delattr(signal, "pthread_sigmask", raising=False)
    monkeypatch.setattr(*moment, interrupted, raising=False)
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff")]) == INTERRUPTED
    state = "all files were written" if is_written else "no file was changed"
    assert capsys.readouterr().err.splitlines()[-1] == f"kwik-migrate: interrupted; {state}"
    assert {path.read_text() for path in paths} == {USERS + (LOADED if is_written else LOAD)}


def test_an_interrupt_between_two_files_gives_the_first_its_bytes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Where signals cannot be held back it may come there."""
    first, second = several_modules(tmp_path, "a", "b")
    write_bytes = Path.write_bytes

    def interrupted(self: Path, data: bytes) -> int:
        if self == second:
            raise KeyboardInterrupt
        return write_bytes(self, data)

    monkeypatch.delattr(signal, "pthread_sigmask", raising=False)
    monkeypatch.setattr(Path, "write_bytes", interrupted)
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff")]) == USAGE_ERROR
    assert capsys.readouterr().err == f"kwik-migrate: cannot write {second}: interrupted; no file was changed\n"
    assert first.read_text() == second.read_text() == USERS + LOAD


@pytest.mark.usefixtures("reports_may_fail")
@pytest.mark.parametrize("step", ["analyse", "REPORTS", "_check"])
@pytest.mark.parametrize("is_hidden", [False, True])
def test_an_interrupt_before_the_files_are_written_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], step: str, *, is_hidden: bool
) -> None:
    """
    The command says so, without a traceback, and the diff of an earlier run is still there.

    LibCST can hide the interrupt: the clean-up after it fails, and only the error of the clean-up arrives. That is no
    error of the file that was at hand, which would be left out while the others are converted, nor one of a report.
    """
    paths, diff = several_modules(tmp_path, "a", "b"), write(tmp_path / "convert.diff", "old\n")

    def interrupted(*_: object) -> None:
        try:
            raise KeyboardInterrupt
        finally:
            if is_hidden:
                {}["a node without a position"]

    monkeypatch.setattr(pipeline, step, (interrupted,) if step == "REPORTS" else interrupted)
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(diff)]) == INTERRUPTED
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "kwik-migrate: interrupted; no file was changed\n")
    assert {path.read_text() for path in paths} == {USERS + LOAD}
    assert diff.read_text() == "old\n"


def test_an_error_of_the_tool_is_not_taken_for_an_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its traceback is what a report about it needs."""
    one_module(tmp_path)

    def fails(*_: object) -> None:
        try:
            {}["first"]
        finally:
            {}["second"]

    monkeypatch.setattr(pipeline, "analyse", fails)
    with pytest.raises(KeyError, match="second"):
        cli.main(["convert", str(tmp_path)])


@pytest.mark.skipif(not FULL.exists(), reason="there is no /dev/full here")
@pytest.mark.parametrize("stream", ["diff", "stdout", "stderr"])
def test_an_output_that_fails_leaves_the_project_as_it_was(tmp_path: Path, stream: str) -> None:
    """The report of the first run is the one to keep, so the files are written once it is out."""
    several_modules(tmp_path, "a", "b")
    write(tmp_path / "src/app/broken.py", "def f(:\n")  # an entry: the report is not empty
    before = tree(tmp_path)
    with FULL.open("w") as full:
        args = ["--diff-out", str(FULL)] if stream == "diff" else []
        done = command("convert", str(tmp_path), *args, **({} if stream == "diff" else {stream: full}))
    assert tree(tmp_path) == before
    assert done.returncode == USAGE_ERROR
    what = {"diff": f"the diff to {FULL}", "stdout": "the report"}.get(stream)
    if what is not None:
        message = f"kwik-migrate: cannot write {what}: No space left on device; no file was changed"
        assert done.stderr.splitlines()[-1] == message
        assert "Exception ignored" not in done.stderr


@pytest.mark.skipif(not Path("/dev/stdout").exists(), reason="there is no /dev/stdout here")
def test_the_diff_can_go_to_a_pipe(tmp_path: Path) -> None:
    """What is no file has no old text to take out."""
    one_module(tmp_path)
    done = command("convert", str(tmp_path), "--diff-out", "/dev/stdout")
    assert (done.returncode, done.stdout[:20]) == (0, "--- a/src/app/m.py\n+")


def test_a_diff_whose_file_cannot_be_emptied_leaves_the_project_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file to which one may only append is opened, and refuses it later."""

    class OnlyAppends(io.BytesIO):
        def truncate(self, _size: int | None = None) -> int:
            raise PermissionError(1, "Operation not permitted")

    path, diff = one_module(tmp_path), write(tmp_path / "convert.diff", "old\n")
    opened = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: OnlyAppends() if self == diff else opened(self, *a, **kw))
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(diff)]) == USAGE_ERROR
    message = f"kwik-migrate: cannot write the diff to {diff}: Operation not permitted; no file was changed\n"
    assert capsys.readouterr().err == message
    assert path.read_text() == USERS + LOAD


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_an_output_that_is_closed_leaves_the_project_as_it_was(tmp_path: Path, stream: str) -> None:
    """A pipe without a reader takes no report, and a stream that the shell has closed is None."""
    several_modules(tmp_path, "a", "b")
    write(tmp_path / "src/app/broken.py", "def f(:\n")
    before = tree(tmp_path)
    assert command("convert", str(tmp_path), first=f"sys.{stream} = None").returncode == USAGE_ERROR
    assert tree(tmp_path) == before
    reader, writer = os.pipe()
    os.close(reader)
    done = command("convert", str(tmp_path), **{stream: writer})
    os.close(writer)
    assert done.returncode == USAGE_ERROR
    if stream == "stdout":
        message = "kwik-migrate: cannot write the report: the reader closed the pipe; no file was changed"
        assert done.stderr.splitlines()[-1] == message
    assert tree(tmp_path) == before


def test_a_name_that_the_terminal_cannot_show_is_escaped(tmp_path: Path) -> None:
    """The report is printed all the same, and the files are written."""
    path = one_module(tmp_path)
    write(tmp_path / "pyproject.toml", ASYNC_M + 'keep_sync = ["app.tools"]\n')
    write(tmp_path / "src/app/tools.py", USERS + LOAD.replace("load", "hourly_è"))
    done = command("convert", str(tmp_path), env=os.environ | {"PYTHONIOENCODING": "ascii"})
    assert done.returncode == 0
    assert r"CV022 [edit] `app.tools.hourly_\xe8`" in done.stdout
    assert path.read_text() == USERS + LOADED


@pytest.mark.parametrize("step", ["analyse", "convert"])
@pytest.mark.parametrize("is_gone", [False, True])
def test_a_file_that_changes_while_the_command_runs_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], step: str, *, is_gone: bool
) -> None:
    """No file is written then, at whatever step it changed; the diff is that of the code that was read."""
    path, other = several_modules(tmp_path, "m", "other")
    done = getattr(pipeline, step)

    def then_saved(*args: object) -> object:
        result = done(*args)
        if is_gone:
            other.unlink()
        else:
            other.write_text(USERS + LOAD + "\ndef added(): ...\n")
        return result

    monkeypatch.setattr(pipeline, step, then_saved)
    diff = tmp_path / "convert.diff"
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(diff)]) == USAGE_ERROR
    message = f"kwik-migrate: {other} changed while the command ran; no file was changed; run it again\n"
    assert capsys.readouterr().err == message
    assert path.read_text() == USERS + LOAD
    assert other.exists() != is_gone
    assert is_gone or "added" in other.read_text()
    assert "added" not in diff.read_text()
    assert "+++ b/src/app/other.py\n" in diff.read_text()


# -- what is converted -----------------------------------------------------------------------------------------


def test_migrations_and_code_with_a_connection_are_left_out(copy_of: Copy, capsys: pytest.CaptureFixture[str]) -> None:
    """The scripts of Alembic and functions that get a ``Connection`` stay as they are, without an entry."""
    root = copy_of("convert_basic")
    write(root / "pyproject.toml", '[tool.kwik-migrate]\nasync_roots = ["app"]\n')
    seed = LOAD.replace("ctx):", "ctx, connection: sa.Connection):")
    files = {
        "src/app/alembic/env.py": USERS + LOAD,
        "src/app/seed.py": "import sqlalchemy as sa\n" + USERS + seed,
        "src/app/plain.py": USERS + LOAD,
    }
    write_files(root, files)
    assert cli.main(["convert", str(root), "--format", "json"]) == 0
    texts = {name: (root / name).read_text() for name in files}
    assert texts == files | {"src/app/plain.py": USERS + LOADED}
    paths = {found["path"] for found in json.loads(capsys.readouterr().out)["entries"]}
    assert not paths & {"src/app/alembic/env.py", "src/app/seed.py"}


def test_the_last_lines_count_what_was_left_out(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A test that nobody converts because of the name of its directory would be missed: the tool reads it."""
    test = "from sqlalchemy.orm import Session\n\ndef test_dates(session: Session) -> None:\n    session.execute(1)\n"
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nexclude = ["src/app/made/**"]\n',
        "tests/alembic/test_dates.py": test,
        "src/app/alembic/env.py": test,
        "src/app/alembic/versions/1_first.py": test,
        "src/app/made/client.py": test,
    }
    write_files(tmp_path, files)
    assert cli.main(["convert", str(tmp_path)]) == 0
    texts = {name: (tmp_path / name).read_text() for name in files}
    assert {name for name, text in texts.items() if text != files[name]} == {"tests/alembic/test_dates.py"}
    # With the `__init__.py` of each package.
    left_out = "4 in src/app/alembic (migrations of Alembic), 2 by `src/app/made/**`"
    assert f"kwik-migrate: Python files that were left out: {left_out}" in capsys.readouterr().err.splitlines()


def test_a_row_of_an_overlay_adds_a_coroutine(tmp_path: Path) -> None:
    """A name that only the overlay knows is awaited."""
    source = "from vendor import fetch\n\ndef load():\n    return fetch()\n"
    path = one_module(tmp_path, source)
    overlay = write(tmp_path / "rows.toml", symbol_row("vendor.fetch"))
    assert cli.main(["convert", str(tmp_path)]) == 0
    assert path.read_text() == source
    assert cli.main(["convert", str(tmp_path), "--manifest-overlay", str(overlay)]) == 0
    assert path.read_text() == "from vendor import fetch\n\nasync def load():\n    return await fetch()\n"


def test_the_options_reach_the_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A list takes several values, in one option or in several, and extends the list of the file."""
    given: list[Config] = []

    def note(root: Path, config: Config) -> Conversion:
        given.append(config)
        return Conversion(ConvertReport(root, config, ConvertResult({}, [], {}, {})), {}, Rewrites({}, {}))

    monkeypatch.setattr(cli, "convert_project", note)
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.tools"]\nrunner = "app.old:runner"\n')
    (tmp_path / "qa").mkdir()
    first, second = (write(tmp_path / f"{name}.toml", symbol_row(f"vendor.{name}")) for name in ("one", "two"))
    args = ["convert", str(tmp_path), "--dry-run", "--keep-sync", "app.a", "app.b:run", "--keep-sync", "app.c"]
    args += ["--async-root", "app.d", "app.e", "--store", "app.auth.Store", "--runner", "app.jobs:runner"]
    args += ["--manifest-overlay", str(first), str(second), "--tests-path", "qa"]
    assert cli.main(args) == 0
    [config] = given
    assert config.keep_sync == ("app.tools", "app.a", "app.b:run", "app.c")
    assert (config.async_roots, config.stores) == (("app.d", "app.e"), ("app.auth.Store",))
    assert (config.runner, config.tests_path) == ("app.jobs:runner", "qa")
    assert config.manifest_overlays == [first, second]


# -- errors of use ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["nowhere"], "no such directory: {root}/nowhere"),
        (["src/app/m.py"], "no such directory: {root}/src/app/m.py"),
        (
            [".", "--keep-sync", "app/tools"],
            "command line: keep_sync: 'app/tools' is not a module or a module:function",
        ),
        ([".", "--tests-path", "../qa"], "tests_path: '../qa' is outside the project at {root}"),
        ([".", "--tests-path", "qa"], "tests_path: no such directory: {root}/qa"),
        (["elsewhere"], "tests_path: no such directory: {root}/elsewhere/test"),
        (["src"], "no pyproject.toml in {root}/src; the nearest one above it is in {root}"),
        ([".", "--diff-out", "src/app/m.py"], "the diff cannot go to a Python file of the project: src/app/m.py"),
        (
            [".", "--dry-run", "--diff-out", "src/new.py"],
            "the diff cannot go to a Python file of the project: src/new.py",
        ),
        ([".", "--diff-out", "m.diff"], "the diff cannot go to a Python file of the project: m.diff"),
        ([".", "--manifest-overlay", "taken.toml"], "duplicate name 'kwik.database.create_session'"),
        ([".", "--manifest-overlay", "missing.toml"], "missing.toml: cannot read the manifest: "),
        ([".", "--diff-out", "missing/convert.diff"], "cannot write the diff to missing/convert.diff: "),
        (["bad"], "{root}/bad/pyproject.toml: [tool.kwik-migrate]: unknown key(s): keep; it can have {keys}"),
    ],
)
def test_an_error_of_use_exits_2_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    """The error is on standard error, in one line; a file for the diff that is there keeps its content."""
    one_module(tmp_path)
    write(tmp_path / "taken.toml", symbol_row("kwik.database.create_session"))
    write(tmp_path / "bad/pyproject.toml", '[tool.kwik-migrate]\nkeep = ["app"]\n')
    write(tmp_path / "elsewhere/pyproject.toml", '[tool.kwik-migrate]\ntests_path = "test"\n')
    write(tmp_path / "old.diff", "old\n")
    (tmp_path / "m.diff").symlink_to("src/app/m.py")
    monkeypatch.chdir(tmp_path)
    before = tree(tmp_path)
    assert cli.main(["convert", str(tmp_path / args[0]), "--diff-out", "old.diff", *args[1:]]) == USAGE_ERROR
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("kwik-migrate: ")
    keys = "async_roots, blocking_modules, exclude, keep_sync, manifest_overlays, runner, stores, tests_path"
    assert message.format(root=tmp_path, keys=keys) in captured.err
    assert captured.err.count("\n") == 1
    assert tree(tmp_path) == before


def test_a_directory_without_a_project_around_it_needs_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The settings and the names of the modules depend on it, but it may be empty."""
    path = one_module(tmp_path)
    (tmp_path / "pyproject.toml").unlink()
    monkeypatch.setattr(cli, "default_root", lambda paths: paths[0])  # whatever is above the temporary directory
    assert cli.main(["convert", str(tmp_path)]) == USAGE_ERROR
    message = f"kwik-migrate: no pyproject.toml in {tmp_path}, nor above it; an empty one is enough\n"
    assert capsys.readouterr().err == message
    (tmp_path / "pyproject.toml").touch()
    assert cli.main(["convert", str(tmp_path)]) == 0
    assert path.read_text() == USERS + LOADED


def test_tests_in_no_directory_of_the_default_name_are_no_error(tmp_path: Path) -> None:
    """A project may have no tests; only a name that somebody has written has to be right."""
    one_module(tmp_path)
    assert not (tmp_path / "tests").exists()
    assert cli.main(["convert", str(tmp_path), "--tests-path", "./tests/"]) == 0


def test_a_setting_that_names_nothing_is_told(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """
    One line for each, wherever it is set; a module, a part of a package, a method and a class are found.

    A name counts where it is defined: one that a module imports, or that is in a file left out, is not found. The line
    shows the form of the setting, because a name in another form can be that of the right place.
    """
    text = "class Books:\n    def one(self): ...\n    def two(self): ...\ndef load(): ...\nrunner = object()\n"
    write_files(tmp_path, {"src/app/export/csv.py": text, "src/app/empty.py": "", "pyproject.toml": ASYNC})
    write_files(tmp_path, {"src/app/__init__.py": "from app.export.csv import load\n"})
    write_files(tmp_path, {"src/app/broken.py": "def f(:\n"})
    settings = [
        *("--keep-sync", "app.export", "app.exprot", "app.export.csv:lode", "app.export.csv:load", "app.empty"),
        *("--keep-sync", "app:load", "app.broken"),
        *("--async-root", "app.export.csv:Books.one", "app.export.csv.Books", "app.export.csv:Books", "ap"),
        *("--store", "app.export.csv.Books", "app.export.csv.load", ""),
        *("--runner", "app.export.csv:missing", "--diff-out", str(tmp_path / "convert.diff")),
    ]
    function = "no module or function (as `app.tools` or `app.export:main`)"
    assert cli.main(["convert", str(tmp_path), *settings]) == 0
    *told, summary, broken = capsys.readouterr().err.splitlines()
    assert summary.startswith("functions_converted=0 ")
    assert "src/app/broken.py" in broken
    assert told == [
        f"kwik-migrate: {name} that the tool reads there; give the place where it is defined"
        for name in (
            f"keep_sync: 'app.exprot' names {function}",
            f"keep_sync: 'app.export.csv:lode' names {function}",
            f"keep_sync: 'app:load' names {function}",
            f"keep_sync: 'app.broken' names {function}",
            f"async_roots: 'app.export.csv:Books' names {function}",
            f"async_roots: 'ap' names {function}",
            "stores: 'app.export.csv.load' names no class (as `app.auth.Store`)",
            "stores: '' names no class (as `app.auth.Store`)",
            "runner: 'app.export.csv:missing' names no variable (as `app.jobs:runner`)",
        )
    ]
    for runner, is_told in (("app.export.csv.runner", True), ("app.export.csv:runner", False)):
        assert cli.main(["convert", str(tmp_path), "--runner", runner]) == 0
        assert (f"runner: {runner!r} names no variable (as `app.jobs:runner`)" in capsys.readouterr().err) == is_told


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
@pytest.mark.parametrize("command_", [["convert", "."], ["prepare", "query", "src"]])
def test_what_links_do_is_told(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command_: list[str],
    args: list[str],
) -> None:
    """A linked file outside the project is rewritten, and what is in a linked directory is not read."""
    source = "from kwik.crud import crud_users\ndef load(session, ctx):\n    session.query(Book).all()\n" + LOAD
    outside, project = write(tmp_path / "lib/m.py", source), tmp_path / "project"
    write_files(project, {"pyproject.toml": ASYNC_M, "src/app/__init__.py": "", "src/app/inside.py": source})
    (project / "src/app/m.py").symlink_to(outside)
    (project / "src/app/n.py").symlink_to("inside.py")
    write(tmp_path / "shared/tools/one.py", "")
    (project / "src/app/shared").symlink_to(tmp_path / "shared")
    monkeypatch.chdir(project)
    assert cli.main([*command_, *args, "--diff-out", str(tmp_path / "made.diff")]) == 0
    said = capsys.readouterr().err.splitlines()
    assert "kwik-migrate: Python files that were left out: any in src/app/shared, which is a link" in said
    verb = "would be" if args else "are"
    assert f"kwik-migrate: files outside the project that {verb} rewritten, where a link leads: {outside}" in said
    assert (outside.read_text() == source) == bool(args)


def test_a_warning_about_the_code_that_is_read_is_no_error(tmp_path: Path) -> None:
    """Python warns of an escape that it does not know when it reads a string; that is not about this tool."""
    source = f"from vendor import router\n{USERS}@router.get('/x/{{y:\\d+}}')\n{LOAD}"
    path = one_module(tmp_path, source)
    done = command("convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff"))
    assert (done.returncode, "Warning" in done.stderr) == (0, False)
    path.write_text(source)
    strict = command("convert", str(tmp_path), "--dry-run", env=os.environ | {"PYTHONWARNINGS": "error"})
    assert strict.returncode == 0


def test_the_help_shows_a_form_that_works(capsys: pytest.CaptureFixture[str]) -> None:
    """``ROOT`` comes first, because the options that take several values would take it too."""
    assert cli.main(["convert", "--help"]) == 0
    shown = " ".join(capsys.readouterr().out.split())
    assert shown.startswith("usage: kwik-migrate convert ROOT [options] ")
    assert "Commit first" in shown


def test_the_examples_of_the_readme_are_valid(tmp_path: Path) -> None:
    """Its settings and its row of an overlay are read as they stand."""
    blocks = re.findall(r"```toml\n(.*?)```", (Path(__file__).parents[2] / "README.md").read_text(), re.DOTALL)
    [settings] = [block for block in blocks if block.startswith("[tool.kwik-migrate]")]
    [row] = [block for block in blocks if block.startswith("[[symbol]]")]
    write(tmp_path / "pyproject.toml", settings)
    config = Config.load(tmp_path, {"manifest_overlays": [write(tmp_path / "kwik-migrate.toml", row)]})
    assert set(tomllib.loads(settings)["tool"]["kwik-migrate"]) == {*STRING_KEYS, *LIST_KEYS}
    assert config.manifest_overlays == [tmp_path / "kwik-migrate.toml"]


def test_a_project_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    """Without a directory the command does not guess one: it writes files."""
    assert cli.main(["convert", "--dry-run"]) == USAGE_ERROR
    assert "ROOT" in capsys.readouterr().err


# -- what is printed -------------------------------------------------------------------------------------------


def test_the_diff_the_summary_and_what_to_run_next_are_on_standard_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """In that order; without a change only the summary is left."""
    one_module(tmp_path)
    diff = tmp_path / "convert.diff"
    assert cli.main(["convert", str(tmp_path), "--dry-run"]) == 0
    shown = capsys.readouterr().err
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(diff)]) == 0
    summary, after = capsys.readouterr().err.splitlines()
    assert shown == f"{diff.read_text()}{summary}\n{after}\n"
    assert diff.read_text().startswith("--- a/src/app/m.py\n+++ b/src/app/m.py\n")
    assert "+    return await crud_users" in diff.read_text()
    assert summary.startswith("functions_converted=1 awaits_inserted_src=1 cv010=0 ")
    assert "import sorter" in after
    assert cli.main(["convert", str(tmp_path)]) == 0
    [summary] = capsys.readouterr().err.splitlines()
    assert summary.startswith("functions_converted=0 ")


def test_json_has_the_severities_and_the_counts_by_family(copy_of: Copy, capsys: pytest.CaptureFixture[str]) -> None:
    """Standard output holds the JSON and nothing else; the counts are those of its entries."""
    root = copy_of("convert_sessions")
    write(root / "tests/test_broken.py", "def f(:\n")
    assert cli.main(["convert", str(root), "--format", "json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    found = payload["entries"]
    assert {"code", "path", "line", "message", "fix", "severity", "family"} == found[0].keys()
    in_tests = [one for one in found if one["path"].startswith("tests/")]
    assert in_tests
    for key, entries in (
        ("counts_by_family", found),
        ("counts_by_family_src", [one for one in found if one not in in_tests]),
    ):
        flat = {(family, name): n for family, counts in payload[key].items() for name, n in counts.items()}
        assert flat == Counter((one["family"] or "none", one["severity"]) for one in entries)
    printed = [part.split("=") for part in captured.err.splitlines()[-3].split()]
    assert payload["summary"] == {name: int(number) for name, number in printed}
    assert payload["counts"] == Counter(one["code"] for one in found)
    assert payload["counts_by_severity"] == Counter(one["severity"] for one in found)


def hand_made_report(root: Path, *found: tuple[str, str], stats: dict[str, FileStats] | None = None) -> ConvertReport:
    """Return the report of a conversion with an entry for each code and path."""
    entries = [
        entry(code, root / path, 1, "found")
        if code in CODES
        else Entry(code, root / path, 1, "failed", severity="edit")
        for code, path in found
    ]
    result = ConvertResult({}, sorted(entries), {root / path: one for path, one in (stats or {}).items()}, {}, 3)
    return ConvertReport(root, Config(root, tests_path="qa"), result)


FOUND = (
    ("CV010", "src/app/m.py"),
    ("CV010", "qa/test_m.py"),
    ("CV022", "src/app/m.py"),
    ("CV030", "src/app/m.py"),
    ("CV030", "qa/test_m.py"),
    ("CV045", "src/app/m.py"),
    ("CV045", "qa/test_m.py"),
    ("CV070", "src/app/m.py"),
    ("CV081", "qa/conftest.py"),
    ("CV082", "qa/conftest.py"),
    ("CV001", "src/app/m.py"),
    ("PARSE", "src/app/broken.py"),
    ("REPORT", ""),
)


def test_the_readme_names_each_field_of_the_json(tmp_path: Path) -> None:
    """Programs read them, so that a new one, or another name, is a decision."""
    payload = json.loads(hand_made_report(tmp_path, ("CV010", "a.py")).to_json())
    expected = {*payload}
    expected |= {f"entries[].{name}" for name in payload["entries"][0]} | {
        f"summary.{name}" for name in payload["summary"]
    }
    readme = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    fields = readme.partition("| Field |")[2].partition("\n\n")[0]
    first_cells = re.findall(r"(?m)^\| (.*?) \|", fields)
    assert set(re.findall(r"`([^`]+)`", " ".join(first_cells))) == expected


def test_the_summary_has_its_numbers_in_a_fixed_order(tmp_path: Path) -> None:
    """The numbers of the application leave out the directory of the tests, whatever its name; the others do not."""
    (tmp_path / "src").mkdir()
    stats = {"src/app/m.py": FileStats(2, 5), "src/app/n.py": FileStats(1, 1), "qa/test_m.py": FileStats(4, 7)}
    summary = hand_made_report(tmp_path, *FOUND, stats=stats).summary()
    assert summary == (
        "functions_converted=7 awaits_inserted_src=6 cv010=1 conversion_edit_src=2 conversion_edit_tests=1"
        " prepare_edit=2 blocking_edit=1 test_edit=1 review=3 info=1 uncalled=3 not_converted=1 failed_reports=1"
    )


def test_an_entry_without_a_family_counts_as_none(tmp_path: Path) -> None:
    """A family or a severity without an entry is left out; what is about the whole project counts as its code."""
    (tmp_path / "src").mkdir()
    report = hand_made_report(tmp_path, ("PARSE", "src/app/broken.py"), ("REPORT", ""), ("CV081", "qa/conftest.py"))
    assert report.counts_by_family() == {"none": {"edit": 2}, "test": {"edit": 1}}
    assert report.counts_by_family(only_sources=True) == {"none": {"edit": 2}}


@pytest.mark.parametrize(
    ("path", "has_src", "expected"),
    [
        ("src/app/m.py", True, True),
        ("src/app/qa.py", True, True),
        ("qa/test_m.py", True, False),
        ("conftest.py", True, False),
        ("app/m.py", False, True),
        ("app/conftest.py", False, True),
        ("conftest.py", False, False),
        ("qa/app/m.py", False, False),
    ],
)
def test_the_code_of_the_application(tmp_path: Path, path: str, *, has_src: bool, expected: bool) -> None:
    """It is what is below ``src``, or the whole project without one, but for the tests and the ``conftest.py``."""
    if has_src:
        (tmp_path / "src").mkdir()
    assert hand_made_report(tmp_path).is_source(tmp_path / path) == expected


def test_a_link_is_where_it_stands(tmp_path: Path) -> None:
    """A file of ``src`` that is a link counts as code; the directory of the tests is found through its link."""
    target = write(tmp_path / "lib/inner.py", "")
    write(tmp_path / "project/src/app/m.py", "").with_name("inner.py").symlink_to(target)
    assert hand_made_report(tmp_path / "project").is_source(tmp_path / "project/src/app/inner.py")
    write(tmp_path / "flat/checks/test_m.py", "")
    (tmp_path / "flat/qa").symlink_to("checks")
    assert not hand_made_report(tmp_path / "flat").is_source(tmp_path / "flat/checks/test_m.py")


def test_the_text_has_the_severity_and_the_fix(tmp_path: Path) -> None:
    """The place and the code come first, as in the other reports; an entry without a fix has one line."""
    result = ConvertResult(
        {},
        [entry("CV022", tmp_path / "a.py", 1, "calls", "await it"), entry("CV001", tmp_path / "b.py", 2, "is")],
        {},
        {},
    )
    report = ConvertReport(tmp_path, Config(tmp_path), result)
    assert report.to_text() == "a.py:1: CV022 [edit] calls\n    fix: await it\nb.py:2: CV001 [info] is\n"


def test_unresolved_and_blocking_calls_of_the_application_come_before_those_of_the_tests(tmp_path: Path) -> None:
    """In the text; all other entries, and the JSON, are in the order of the paths."""
    codes = ("CV010", "CV030", "CV070")
    paths = ("app/m.py", "qa/test_m.py", "zoo/m.py")
    report = hand_made_report(tmp_path, *((code, path) for path in paths for code in codes))
    lines = [line.split(" ")[:2] for line in report.to_text().splitlines()]
    assert lines == [
        ["app/m.py:1:", "CV010"],
        ["app/m.py:1:", "CV030"],
        ["app/m.py:1:", "CV070"],
        ["qa/test_m.py:1:", "CV030"],
        ["zoo/m.py:1:", "CV010"],
        ["zoo/m.py:1:", "CV030"],
        ["zoo/m.py:1:", "CV070"],
        ["qa/test_m.py:1:", "CV010"],
        ["qa/test_m.py:1:", "CV070"],
    ]
    shown = [(one["path"], one["code"]) for one in json.loads(report.to_json())["entries"]]
    assert shown == [(path, code) for path in paths for code in codes]


def test_the_number_of_converted_functions_that_nothing_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """They have no entry, so the summary says how many there are."""
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": USERS + LOAD + LOAD.replace("load", "again")})
    assert cli.main(["convert", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert " info=0 uncalled=2 not_converted=0 failed_reports=0\n" in captured.err


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_the_files_that_were_not_converted_are_named_last(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    """The others are converted and expect them to be, so the summary counts them, and the last lines name them."""
    page, broken, path = several_modules(tmp_path, "z", "broken", "m")
    page.write_text(f"{USERS}\x0c{LOAD}")  # LibCST loses the form feed, so the file stays as it is
    broken.write_text("def f(:\n")
    assert cli.main(["convert", str(tmp_path), "--diff-out", str(tmp_path / "convert.diff"), *args]) == 0
    captured = capsys.readouterr()
    summary, _, *last = captured.err.splitlines()
    assert summary.endswith(" not_converted=2 failed_reports=0")
    assert last == [
        f"kwik-migrate: src/app/{name} was not converted: see its PARSE entry" for name in ("broken.py", "z.py")
    ]
    assert "src/app/z.py:1: PARSE [edit] the file was not converted: " in captured.out
    assert page.read_text() == f"{USERS}\x0c{LOAD}"
    assert path.read_text() == USERS + (LOAD if args else LOADED)


@pytest.mark.usefixtures("reports_may_fail")
@pytest.mark.parametrize("args", [[], ["--dry-run"], ["--format", "json"]])
def test_a_report_that_fails_does_not_look_like_nothing_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    """The first entry, the summary, the JSON and the last line all say so, also when nothing else is to be done."""

    def report(*_: object) -> list[Entry]:
        msg = "no way"
        raise RuntimeError(msg)

    path = one_module(tmp_path / "project", USERS + LOADED)
    monkeypatch.setattr(pipeline, "REPORTS", (report,))
    monkeypatch.setitem(pipeline.CODES_OF, report, "CV070 and CV071")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["convert", "project", *args]) == 0
    captured = capsys.readouterr()
    summary, last = captured.err.splitlines()
    assert summary.endswith(" not_converted=0 failed_reports=1")
    assert last == "kwik-migrate: the report is not complete: see its REPORT entry"
    message = "this list is not complete: it lacks all CV070 and CV071, since `"
    if "json" in args:
        payload = json.loads(captured.out)
        [found] = payload["entries"]
        assert (found["code"], found["path"], found["severity"]) == ("REPORT", ".", "edit")
        assert found["message"].startswith(message)
        assert payload["summary"]["failed_reports"] == 1
        assert payload["counts_by_family_src"] == {"none": {"edit": 1}}
    else:
        assert captured.out.startswith(f".:1: REPORT [edit] {message}")
    assert path.read_text() == USERS + LOADED


def test_a_form_feed_does_not_end_a_line_of_the_diff(tmp_path: Path) -> None:
    """A line of the diff is a line of the file, as for the programs that apply it."""
    one_module(tmp_path, f"{USERS}\nX = '''\n\x0cpage\n'''\n{LOAD}")
    [diff] = convert_project(tmp_path, Config.load(tmp_path)).diffs.values()
    assert " \x0cpage\n" in diff
    assert "No newline" not in diff
